import os
import re
import signal
import logging
import gevent
import subprocess
import math
import errno
import time
import copy
import io
from mxcubecore.BaseHardwareObjects import HardwareObjectState
from enum import (
    Enum,
    unique,)
from shutil import copyfile
import cv2
import h5py
import numpy as np
from scipy import optimize
from scipy.ndimage.filters import gaussian_filter
from datetime import datetime
import matplotlib.pyplot as plt
from matplotlib.patches import Circle, Rectangle
from matplotlib import cm
from mxcubecore import HardwareRepository as HWR
from mxcubecore.HardwareObjects.abstract.AbstractXrayCentring import AbstractXrayCentring
from mxcubecore.BaseHardwareObjects import HardwareObject
from PyTango import DeviceProxy
from mxcubecore.HardwareObjects.SampleView import Shape, Line, Point, Grid
from mxcubecore.HardwareObjects.CreateDirClient import CreateDirectoryClient
from mxcubecore.HardwareObjects.SOLEIL.PX1.px1_wait import nearest, wait_until

log = logging.getLogger('HWR')
gevent.monkey.patch_all()

@unique
class PX1PandaCollectStates(Enum):
    """Shutter states definitions."""
    OFF = HardwareObjectState.OFF, "ON"

class DialsProcessing(object):
    def __init__(self):
        pass

    def start_processing_mesh(self, master_file):
        pass

    def start_processing_helical(self, master_file):
        pass

    def get_results(self):
        pass

    def results_ready(self):
        pass

class SimulatedProcessing(DialsProcessing):
    def __init__(self):
        pass

    def start_processing(self, master_file):
        pass

    def get_results(self):
        pass

    def results_ready(self):
        pass


class PX1XrayCentring(AbstractXrayCentring):
    #STATES = PX1PandaCollectStates

    default_prefix = 'xraycent'

    process_pc = 'process2'

    mesh_exptime = 0.1 # time (in seconds) to expose frames

    nb_helical_scans = 2
    default_omega_relative = 120
    helical_exptime = 0.1

    minspots = 10 # minimum number of spots for image to be considered

    mpl_colormap = 'hot' # matplotlib colormap used for heatmap
    on_crystal_rgb = [0, 200, 0]    # grid cell murko sees on the crystal
    off_crystal_rgb = [220, 0, 0]   # grid cell off the crystal

    processing_classes = {
        'simulated': SimulatedProcessing,
        'dials': DialsProcessing,
    }

    # values used for gaussian blur and filtered pass
    blur_repeat = 4
    sigma = 2
    filter_highpass = 0.60

    grid_fallback_size_mm = 0.4
    grid_max_area_mm2 = 0.25

#####
# COMMENTED OUT BY LEO ON 2020-07-20 TO CHECK BEHAVIOUR
#    default_velocity = 100
#####

    def __init__(self,*args):

        HardwareObject.__init__(self,*args)

        self.sampx_mot = None
        self.sampy_mot = None
        self.phiy_mot = None
        self.kappa_mot = None
        self.kappaphi_mot = None
        self.omega_saved = None
        self.px1env_hwo = None
        self.lightarm_hwo = None
        self.graphics_manager_hwo = None
        self.session_hwo = None
        self.smargon_hwo = None
        self.groupname = None
        self.errmsg = ""
        self.state = None
        self.snapshot_files = []
        self.log_file = ""
        self.processing_method = ""
        self.waiting_grid = False
        self.proc_display = None
        self.only_helical = False
        self.mesh_grid = None
        self.lines = []
        self.found_spots = False
        self.sample_prefix = None

    def init(self):
        self.centring_task = None
        self.flag_is_centring = False
        self.collect_dev = DeviceProxy(self.get_property('tangoname'))
        self.collect_dev.set_timeout_millis(20000)
        self.collect_state_chan = self.get_channel_object("state")
        self.sgonaxis_dev = DeviceProxy(self.get_property('sgonaxis'))
        try:
            self.omega_relative = float( self.get_property('omega_increment') )
        except BaseException as e:
            self.omega_relative = self.default_omega_relative

        self.testmode = self.get_property('testmode')
        self.processing_method = self.get_property('processing')
        #self.processing = self.processing_classes.get(self.processing_method, None)
        self.minidiff = HWR.beamline.diffractometer

        create_dir_address = self.get_property('mxcube_createdir_server')
        self.createdir_client = CreateDirectoryClient(create_dir_address)

        self.user_enabled = self.get_property("user_enable")

        log.debug(" XRAY CENTRING is in %s", self.testmode and "TEST MODE" or "REAL MODE")
        log.debug(" XRAY CENTRING using omega_increment %3.2f", self.omega_relative)

        self.omega_mot = self.get_object_by_role('omega')
        self.sampx_mot = self.get_object_by_role('sampx')
        self.sampy_mot = self.get_object_by_role('sampy')
        self.phiy_mot = self.get_object_by_role('phiy')
        self.phiz_mot = self.get_object_by_role('phiz')
        self.kappa_mot = self.get_object_by_role('kappa')
        self.kappaphi_mot = self.get_object_by_role('kappa_phi')

        self.motors_dict = {
            'phi': self.omega_mot,
            'phiy': self.phiy_mot,
            'sampx': self.sampx_mot,
            'sampy': self.sampy_mot,
            'phiz': self.phiz_mot,
            'kappa': self.kappa_mot,
            'kappa_phi': self.kappaphi_mot,
        }

        self.px1env_hwo = self.get_object_by_role('px1environment')
        self.lightarm_hwo  = self.get_object_by_role('lightarm')
        self.graphics_manager_hwo = self.get_object_by_role('graphics_manager')
        self._shape = None
        self.session_hwo = self.get_object_by_role('session')
        self.smargon_hwo = self.get_object_by_role('smargon')
        self.beaminfo_hwo = self.get_object_by_role('beaminfo')
        self.gevent_event = gevent.event.Event()
        # AbstractXrayCentring.pre_execute runs only when READY
        self.update_state(self.STATES.READY)

    def define_state(self):
        motstate = self.get_channel_object("state").get_value() #self.collect_state_chan.get_value()
        ho_state = self.motstate_to_state(motstate)
        self.state = "ON" if ho_state.name == "READY" else self.state

    def motstate_to_state(self, motstate):
        motstate = str(motstate)
        if motstate in ["OFF", "STANDBY"]: #normal for PX11Energy
            state = self.STATES.READY
        elif motstate in ["MOVING", "RUNNING", "EXTRACT"]:
            state = self.STATES.BUSY
        elif motstate in ["FAULT", "DISABLE"]:
            state = self.STATES.FAULT
        else:
            state = self.STATES.UNKNOWN
        return state

    """def open_dialog(self, dict_dialog):
        # If necessary unblock dialog
        if not self.gevent_event.is_set():
            self.gevent_event.set()
        self.params_dict = dict()
        if "reviewData" in dict_dialog and "inputMap" in dict_dialog:
            review_data = dict_dialog["reviewData"]
            for dict_entry in dict_dialog["inputMap"]:
                if "value" in dict_entry:
                    value = dict_entry["value"]
                else:
                    value = dict_entry["defaultValue"]
                self.params_dict[dict_entry["variableName"]] = str(value)
            self.emit("parametersNeeded", (review_data,))
            self.state.value = "OPEN"
            self.gevent_event.clear()
            while not self.gevent_event.is_set():
                self.gevent_event.wait()
                gevent.sleep(0.1)
        return self.params_dict"""

    def get_values_map(self):
        return self.params_dict

    def set_values_map(self, params):
        self.params_dict = params
        self.gevent_event.set()

    def get_available_workflows(self):
        workflow_list = list()
        no_wf = len(self["workflow"])

        for wf_i in range(no_wf):
            wf = self["workflow"][wf_i]
            dict_workflow = dict()
            dict_workflow["name"] = str(wf.title)
            dict_workflow["path"] = str(wf.path)
            try:
                req = [r.strip() for r in wf.get_property("requires").split(",")]
                dict_workflow["requires"] = req
            except (AttributeError, TypeError):
                dict_workflow["requires"] = []
            dict_workflow["doc"] = ""
            workflow_list.append(dict_workflow)

        self.define_state()
        return workflow_list

    default_transmission_xray = 25

    optical_centring_timeout = 120  # s, one murko centring incl. the final move

    def _prepare_optical(self, zoom, timeout):
        """No centring running, the mount over, the sample lit at zoom."""
        md = self.minidiff
        if not md.wait_centring_done(timeout):
            raise RuntimeError(
                "PX1XrayCentring: previous centring still running after %s s, "
                "not starting at %s" % (timeout, zoom)
            )

        # After a mount still running, if any, and once the goniometer has
        # settled; the mount goes on when its CENTRING phase has failed
        with md.smargon.procedure("%s start" % zoom):
            if not md.px1env_ho.ready_for_centring():
                md.prepare_centring()

        if not md.move_zoom(zoom):
            raise RuntimeError("PX1XrayCentring: zoom did not reach %s" % zoom)

    def run_positioning(self):
        """Bring the tip of the mounted pin to the beam, at zoom 1. Raises
        when there is no sample or it cannot be brought there. The murko
        centring does without: it must not depend on the classical finder."""
        self._prepare_optical("zoom1", self.optical_centring_timeout)
        if self.minidiff.finder == "murko":
            return True
        t0 = time.time()
        self.minidiff.position()
        log.info("[UC] positioning done in %.1f s", time.time() - t0)
        return True

    def run_optical_centring(self, zoom, settle=None, timeout=None):
        """Set the zoom level and run ONE automatic (murko) centring, to the end.

        Called twice (zoom1 then zoom2) by the optical centring tasks of an
        unattended collect. It waits for the real end of each step and never
        sends a centring while another one runs, so the zoom2 task cannot
        change the zoom under the zoom1 centring.

        `settle` is accepted for compatibility and ignored: the zoom move is
        waited for on the motor itself.

        Returns True when the centring produced a valid position. Raises its
        error, or when a previous centring is still running or this one does
        not finish.
        """
        md = self.minidiff
        timeout = timeout or self.optical_centring_timeout

        self._prepare_optical(zoom, timeout)

        t0 = time.time()
        md.start_centring_method(md.CENTRING_METHOD_AUTO)
        if not md.wait_centring_done(timeout):
            md.cancel_centring_method()
            md.wait_centring_done(10)
            raise RuntimeError(
                "PX1XrayCentring: %s centring did not finish in %s s" % (zoom, timeout)
            )

        error = getattr(md, "last_centring_error", None)
        if isinstance(error, Exception):  # not a GreenletExit, a cancel
            raise error

        valid = bool(md.centring_status.get("valid"))
        log.info(
            "[UC] optical centring %s %s in %.1f s",
            zoom, "done" if valid else "FAILED", time.time() - t0,
        )
        return valid

    def run_reconstruction(self, zoom):
        """One more turn at zoom for the 3D model (PX1MiniDiff.reconstruct).

        It only makes the centring better: whatever goes wrong, the sample is
        where the zoom 2 centring put it, and the collect goes on.
        """
        model = self.minidiff.reconstruction
        if model is None or zoom not in model.zooms or self.minidiff.finder == "murko":
            return
        t0 = time.time()
        try:
            self._prepare_optical("zoom%d" % zoom, self.optical_centring_timeout)
            self.minidiff.reconstruct()
            log.info("[UC] reconstruction at zoom %d done in %.1f s", zoom, time.time() - t0)
        except Exception as error:
            log.exception("[UC] reconstruction at zoom %d failed", zoom)
            logging.getLogger("user_level_log").warning("Reconstruction at zoom %d failed (%s): going on" % (zoom, error))

    def begin_centring_session(self, prefix, grid=None):
        """Prepare the grid scan of ONE sample, before run_grid_scan().

        Without grid (unattended collect): build the grid shape from murko,
        then the report + snapshots. With grid (drawn by the user, X-ray
        centring task): scan that grid, without report or snapshots.
        prefix names the result directories. The grid shape must be added
        before prepare(), which reads it from SampleView.
        """
        self.sample_prefix = prefix
        self.found_spots = False
        self.lines = []  # the 1D grids of the line scans, one added by each
        # The shapes must go to the sample view the web client listens to
        # (not loaded yet when init runs)
        self.graphics_manager_hwo = HWR.beamline.sample_view or self.graphics_manager_hwo
        t0 = time.time()
        report = grid is None  # a grid drawn by the user: no report

        if report:
            # Clear the shape store here rather than relying on mount_sample's
            # sample_view.clear_all() and finalize_session's clear having run in the
            # right order: the grid must never inherit a shape from a previous
            # sample, whatever the mount/unmount interleaving was.
            try:
                self.graphics_manager_hwo.clear_all()
            except Exception:
                log.exception("[UC] could not clear shapes before building the grid")

            # ---- build the grid shape from murko analysis (zoom2 centred) ----
            # The grid is drawn on this image: it must show the sample after the
            # centring's last rotation and XYZ move, not a frame from before.
            if self.minidiff.reconstruction and self.minidiff.reconstruction.zooms:
                # The grid may be bigger than the view of the last turn
                self._prepare_optical("zoom2", self.optical_centring_timeout)
            self.smargon_hwo.wait_ready()
            self.minidiff.turn_face_on()
            self.minidiff.wait_fresh_frame()
            log.info("[UC] grid drawn at omega %.2f", self.omega_mot.get_position())
            x1, y1, x2, y2 = self.generateGridFromAnalysis(
                self.minidiff, RATIO=1, forceSquaredGrid=False, useInsideLoop=False
            )
            zoom_position = self.minidiff.zoom.get_value()
            beam_size_x = HWR.beamline.beam.get_beam_size()[0] * self.minidiff.zoom.positions[zoom_position]['calibrationData']['pixelsPerMmY']
            number_colums = math.ceil((x2 - x1) / beam_size_x)
            x2n = x1 + number_colums * beam_size_x
            beam_size_y = HWR.beamline.beam.get_beam_size()[1] * self.minidiff.zoom.positions[zoom_position]['calibrationData']['pixelsPerMmZ']
            number_lines = math.ceil((y2 - y1) / beam_size_y)
            y2n = y1 + number_lines * beam_size_y

            mpos_left_top = self.minidiff.get_centred_point_from_coord(x1, y1)
            mpos_right_bottom = self.minidiff.get_centred_point_from_coord(x2n, y2n)
            mpos_list = [mpos_left_top, mpos_right_bottom]
            # screen_coord is the grid's top-left corner: that is what
            # get_xcentring_deltas_start_end_mm, Grid.as_dict and the web
            # client's DrawGridPlugin read. The centre put the mesh half a grid
            # right of and below the loop.
            screen_coords = [x1, y1]

            grid = Grid(mpos_list, screen_coords)
            grid.width = x2n - x1
            grid.height = y2n - y1
            grid.cell_count_fun = "zig-zag"
            # Cell size and spacing in microns, as the web client draws them
            grid.cell_h_space = 0
            grid.cell_height = HWR.beamline.beam.get_beam_size()[1] * 1000
            grid.cell_v_space = 0
            grid.cell_width = HWR.beamline.beam.get_beam_size()[0] * 1000
            grid.label = "Grid"
            grid.num_cols = number_colums
            grid.num_rows = number_lines
            grid.selected = False
            grid.pinned = True
            self.graphics_manager_hwo.add_shape(grid)
            self.show_crystal_on_grid(grid, beam_size_x, beam_size_y)
            self.graphics_manager_hwo.emit("shapesChanged")
            log.info(
                "[UC-time] grid: murko grid %.1f s (%d x %d cells, screen x %d..%d y %d..%d "
                "of %s x %s)",
                time.time() - t0, number_lines, number_colums, x1, x2n, y1, y2n,
                os.getenv("MURKO_SIZEX"), os.getenv("MURKO_SIZEY"),
            )
            t0 = time.time()
        else:
            log.info("[UC] X-ray centring on %s (%d x %d cells)", grid.id, grid.num_rows, grid.num_cols)
            # From here the drawn grid is a scan grid like the unattended
            # collect's: locked on the sample (prepare), following it as the
            # scan moves it, faded rather than hidden while omega turns
            grid.pinned = True
            grid.selected = False
            # Scanned at the omega it was drawn at, which prepare() reads
            omega = grid.get_centred_position().as_dict().get("phi")
            if omega is not None:
                self.omega_mot.sync_move(nearest(omega, self.omega_mot.get_position()))
        self.flag_is_centring = True

        # ---- prepare report + snapshots (setup half of do_xcentring) ----
        self.Y = []
        self.errmsg = ""
        self.emit('xcentringInfo', 'running', 'Preparing')
        HWR.beamline.transmission.set_value(self.default_transmission_xray)
        self.prepare(grid)
        self.moved = True
        if report:
            self.prepare_report()
            log.info("[UC-time] grid: prepare + report figure %.1f s", time.time() - t0)
            t0 = time.time()
            output_directory = self.get_process_directory()
            self.collect_snapshots(output_directory)
            self.snapshots_to_report()
            log.info("[UC-time] grid: report snapshots %.1f s", time.time() - t0)
        if not self.wait_envready():
            self.emit('xcentringInfo', 'running',
                      'Error waiting for environment. Cannot continue')
            raise RuntimeError("PX1XrayCentring: environment not ready for centring")

    def finalize_session(self, unload=True):
        """Clear graphics and, when asked, unload the sample.

        Run by the unmount task of an unattended collect, also after a failed
        centring. unload is False while another sample follows: the pin then
        stays on the goniometer and the next mount is a chained load (CATS
        Exchange) rather than an unload followed by a plain load.
        """
        try:
            # The web client's sample view: graphics_manager_hwo is still the
            # Qt4 one when no grid scan ran (e.g. failed optical centring)
            HWR.beamline.sample_view.clear_all()
        except Exception:
            log.exception("Error clearing graphics at end of unattended collect")
        self.found_spots = False
        self.sample_prefix = None
        # The next pin may be mounted by hand, without mount_finished
        self.minidiff.scan = self.minidiff.placed = self.minidiff.empty = None

        if not unload:
            return

        sc = HWR.beamline.sample_changer
        sample = sc.get_loaded_sample()
        if sample is None:
            return
        try:
            # Go through the public unload() so the changer state machine
            # runs: assert_can_execute_task, _set_state(Unloading),
            # update_info() and the loadedSampleChanged signal the web client
            # needs to see that the goniometer is empty again.
            # PX1Cryotong.unload is the only override that takes wash;
            # AbstractSampleChanger.unload has a different signature and
            # raises when nothing is loaded.
            if hasattr(sc, "cancel_souflette"):
                sc.unload(sample, wait=True, wash=False)
            else:
                sc._do_unload(sample, wash=False)
        except Exception:
            log.exception("Error during unload at end of unattended collect")

    def generateGridFromAnalysis(self, minidiff, RATIO=1, forceSquaredGrid=False, useInsideLoop=True, safeGuard=True):

        # Automatic grid coordinates generation from murko analysis
        snapshot, imgName = minidiff.takePictureAnalysis()
        w, h, r, c = minidiff.estimate_click(snapshot, imgName=imgName, useInsideLoop=useInsideLoop)
        og_h, og_w = int(os.getenv("MURKO_SIZEY", snapshot.shape[0])), int(os.getenv("MURKO_SIZEX", snapshot.shape[1]))

        zoom_position = minidiff.zoom.get_value()
        zoom_Y, zoom_Z = minidiff.zoom.positions[zoom_position]['calibrationData']['pixelsPerMmY'], minidiff.zoom.positions[zoom_position]['calibrationData']['pixelsPerMmZ']

        maxWidth = (self.grid_fallback_size_mm * zoom_Y) / og_w
        maxHeight = (self.grid_fallback_size_mm * zoom_Z) / og_h

        predicted_width_mm = (w * og_w) / zoom_Y
        predicted_height_mm = (h * og_h) / zoom_Z
        predicted_area_mm2 = predicted_width_mm * predicted_height_mm

        if safeGuard and not predicted_area_mm2 > 0:  # nor NaN, from murko
            # Never a grid beside the sample: the sample is unmounted
            raise RuntimeError("no loop and no crystal to draw a grid on")
        if safeGuard and predicted_area_mm2 > self.grid_max_area_mm2:
            log.warning("GenerateGridFromAnalysis: grid area %.3f mm2 too large, setting forced grid size", predicted_area_mm2)
            w = maxWidth
            h = maxHeight

        if (forceSquaredGrid):
            _, _, r, c = minidiff.estimate_click(snapshot, imgName=imgName, useInsideLoop=useInsideLoop)
            if (r == 0.5 and c == 0.5):
                logging.getLogger("HWR").debug('There will be an issue in murko here !!!!!!!!!!!!!!!!!!!!!!!!!!!!')
            w = maxWidth
            h = maxHeight

        # (x1, y1, x2, y2) = (Left, Top, Right, Bottom)
        y1 = int((r - (h / 2) * RATIO) * og_h)
        x1 = int((c - (w / 2) * RATIO) * og_w)
        y2 = int((r + (h / 2) * RATIO) * og_h)
        x2 = int((c + (w / 2) * RATIO) * og_w)

        return x1, y1, x2, y2

    def show_crystal_on_grid(self, grid, cell_width, cell_height):
        """Colour the grid cells green on the crystal murko saw, red off it.

        For display only: the whole grid is still scanned and analysed. A
        cell is on the crystal when any pixel of it is. The crystal outline
        is kept on the grid (crystal_outline, points relative to its top-left
        corner) so the web client draws it with the grid and moves it along.
        cell_width/cell_height are in pixels. Without a crystal mask from
        murko every cell is green.
        """
        mask = self.minidiff.crystal_mask
        x1, y1 = grid.screen_coord[:2]
        on = np.ones((grid.num_rows, grid.num_cols), dtype=bool)
        grid.crystal_outline = []

        if mask is not None:
            for (row, col), _ in np.ndenumerate(on):
                top = max(int(y1 + row * cell_height), 0)
                left = max(int(x1 + col * cell_width), 0)
                on[row, col] = mask[
                    top:max(int(y1 + (row + 1) * cell_height), 0),
                    left:max(int(x1 + (col + 1) * cell_width), 0),
                ].any()
            contours = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[-2]
            if contours:
                outline = cv2.approxPolyDP(max(contours, key=cv2.contourArea), 1.5, True)
                grid.crystal_outline = [
                    [int(x - x1), int(y - y1)] for x, y in outline.reshape(-1, 2)
                ]

        log.info(
            "[UC] %d of %d grid cells on the crystal%s",
            on.sum(), on.size, "" if mask is not None else " (murko gave no crystal mask)",
        )
        self.graphics_manager_hwo.set_grid_data(
            grid.id,
            {
                index: [index, self.on_crystal_rgb if cell else self.off_crystal_rgb]
                for index, cell in enumerate(on.flat, start=1)
            },
            None,
        )

    def show_spots_on_shape(self, shape, spots):
        """Colour the cells of a grid (mesh, or the 1D grid of a line) by spots.

        spots has one value per cell, row by row from the top-left corner
        (the order the report uses). Cells without spots keep their colour.
        """
        spots = np.asarray(spots).reshape(-1)
        most = spots.max() if spots.size else 0
        if most <= 0:
            return
        cmap = cm.get_cmap(self.mpl_colormap)
        # Few spots dark red, most spots white-yellow: readable on the video
        result = {
            index: [index, [int(255 * c) for c in cmap(0.35 + 0.65 * value / most)[:3]]]
            for index, value in enumerate(spots, start=1)
            if value > 0
        }
        self.graphics_manager_hwo.set_grid_data(shape.id, result, None)

    def add_line(self, index, omega):
        """The Line of line scan index and its 1D grid, as run_helical programmed it.

        The Line goes from the programmed start to the programmed end (top
        and bottom of the scanned line) at the scan's omega; the grid over
        it is one column as wide as the beam, one cell per image, for the
        heatmap. Both are in the camera plane during the scan, then locked
        on the sample and drawn as their projection. Returns the grid.
        """
        (x, y_start, z_start), (_, y_end, z_end) = self.helical_start, self.helical_end
        mpos_list = [
            {"phi": omega, "phiy": x, "sampy": y_start, "phiz": y_start, "sampx": z_start},
            {"phi": omega, "phiy": x, "sampy": y_end, "phiz": y_end, "sampx": z_end},
        ]
        beam_width = HWR.beamline.beam.get_beam_size()[0]
        # The grid's top-left and bottom-right corners: a larger phiy is
        # further left on screen
        corners = [
            dict(mpos_list[0], phiy=x + beam_width / 2.0),
            dict(mpos_list[1], phiy=x - beam_width / 2.0),
        ]
        to_screen = self.minidiff.motor_positions_to_screen
        line = Line(mpos_list, [pos for mpos in mpos_list for pos in to_screen(mpos)])
        grid = Grid(corners, [pos for mpos in corners for pos in to_screen(mpos)])
        # Sizes in pixels and, for the cells, in microns
        grid.width = beam_width * self.minidiff.pixels_per_mm_x
        grid.height = self.helical_y_extent * self.minidiff.pixels_per_mm_y
        grid.cell_width = beam_width * 1000
        grid.cell_height = self.helical_y_extent / self.helical_nimgs * 1000
        grid.cell_h_space = grid.cell_v_space = 0
        grid.num_cols, grid.num_rows = 1, self.helical_nimgs
        grid.name = "+%d" % (self.omega_relative * (index + 1))
        for shape in (line, grid):
            shape.selected = False
            shape.pinned = True
            self.graphics_manager_hwo.add_shape(shape)
        return grid

    def is_user_enabled(self):
        return self.user_enabled

    def set_groupname(self, groupname):
        log.debug("PX1XrayCentring / groupname is %s\n", str(groupname))
        self.groupname = str(groupname)

    def set_prefix(self, prefix):
        self.prefix = prefix

    def get_prefix(self):
        return self.prefix

    def start_xcentring(self):
        log.debug('PX1XrayCentring - starting xcentring %s', self.testmode and "SIMULATED" or "")

        self.mesh_nb_lines = 0
        self.mesh_img_per_line = 0

        self.emit('xcentringStarted')
        self.moved = False
        self.waiting_grid = True
        self.emit('xcentringInfo','user_input', 'Please select area to scan')
        self.graphics_manager_hwo.select_xcentring_area()
        self.log_msg("<Starting xray centring procedure>")

    def get_xcentring_deltas_start_end_mm(self):
        # Offset must be measured from the BEAM CENTER (not shape center) to each corner of the grid in pixels
        beam_pos = HWR.beamline.beam.get_beam_position_on_screen()
        extent_dx_pix = self.mesh_grid.width
        extent_dy_pix = self.mesh_grid.height

        start_dx_pix = self.shape_coords[0] - beam_pos[0]
        start_dy_pix =  self.shape_coords[1] - beam_pos[1]

        end_dx_pix = self.shape_coords[0] + extent_dx_pix - beam_pos[0]
        end_dy_pix = self.shape_coords[1] + extent_dy_pix - beam_pos[1]

        """extent_dy_pix =  self.mesh_grid.height
        cent_x_pix = self.shape_coords[0] + extent_dx_pix/2
        cent_y_pix = self.shape_coords[1] + extent_dy_pix/2
        start_dx_pix = self.shape_coords[0] - cent_x_pix
        start_dy_pix = self.shape_coords[1] - cent_y_pix
        end_dx_pix = self.shape_coords[0] + self.mesh_grid.width - cent_x_pix
        end_dy_pix = self.shape_coords[1] + self.mesh_grid.height - cent_y_pix"""

        start_dx_mm = -start_dx_pix / float(self.mesh_grid.pixels_per_mm[0])
        start_dy_mm = start_dy_pix / float(self.mesh_grid.pixels_per_mm[1])
        end_dx_mm = -end_dx_pix / float(self.mesh_grid.pixels_per_mm[0])
        end_dy_mm = end_dy_pix / float(self.mesh_grid.pixels_per_mm[1])
        extent_dx_mm = extent_dx_pix / float(self.mesh_grid.pixels_per_mm[0])
        extent_dy_mm = extent_dy_pix / float(self.mesh_grid.pixels_per_mm[1])

        return start_dx_mm, start_dy_mm, end_dx_mm, end_dy_mm, extent_dx_mm, extent_dy_mm

    def set_grid_and_continue(self):

        self.waiting_grid = False

        nlines = self.mesh_grid.num_rows
        nimgs = self.mesh_grid.num_cols # per line

        start_dx, start_dy, end_dx, end_dy, extent_x, extent_y = \
              self.get_xcentring_deltas_start_end_mm()

        log.debug("GRID defined by user.  nlines: %s, nimgs: %s\n", nlines, nimgs)
        log.debug("  extent_x = %3.4f, extent_y = %3.4f", extent_x, extent_y)
        log.debug("  ps_startx = %3.4f , ps_starty = %3.4f\n", start_dx, start_dy)
        log.debug("  ps_endx = %3.4f , ps_endy = %3.4f\n", end_dx, end_dy)

        if not nlines or not nimgs:
            log.debug("WRONG Grid / no lines or no images")
            self.emit('xcentringInfo', 'error', 'Wrong GRID')
            return

        self.mesh_nb_lines = nlines
        self.mesh_img_per_line = self.mesh_grid.num_cols

        self.mesh_dx_start = start_dx
        self.mesh_dy_start = start_dy
        self.mesh_dx_end = end_dx
        self.mesh_dy_end = end_dy

        self.mesh_x_extent = extent_x
        self.mesh_y_extent = extent_y

        self.helical_nimgs = self.mesh_nb_lines * 2
        self.helical_y_extent = extent_y
        self.helical_y_step = float(self.helical_y_extent) / self.helical_nimgs
        self.helical_y_halfstep = self.helical_y_step / 2.0

        if self.mesh_nb_lines > 1:
            self.mesh_y_interval_size = extent_y / self.mesh_nb_lines
        else:
            self.mesh_y_interval_size = 0
        self.set_base_directories()

    def stop_xcentring(self):
        log.debug('PX1XrayCentring - stopping xcentring')
        self.log_msg("!! xcentring stopped by user")

        if self.waiting_grid:
            self.graphics_manager_hwo.stop_select_xcentring_area()
            self.waiting_grid = False
            self.xcentring_done()

        if self.centring_task is not None:
            self.centring_task.kill()

        if self.is_running():
            self.collect_dev.Stop()

        self.xcentring_done()

    def xcentring_done(self,task=None):
        log.debug('PX1XrayCentring - xcentring finished')
        self.log_msg("xcentring FINISHED")
        self.graphics_manager_hwo.end_xcentring()
        self.finish_centring()
        self.flag_is_centring = False

    def xcentring_exception(self,task):
        log.debug('PX1XrayCentring - xcentring exception')
        self.log_msg("!! xcentring ended with error: %s" % self.errmsg)
        self.emit('xcentringFailed', self.errmsg)
        self.xcentring_restore()
        self.xcentring_done(task)

    def close_and_wrapup(self):
        self.stop_xcentring()
        self.graphics_manager_hwo.delete_xraycent_area()
        self.close_report_display()

    # MAIN CENTRING routine
    def do_xcentring(self):
        """Mesh + line scans + centring fit, the centred point ends on the beam.

        Run by execute() (X-ray centring task) after begin_centring_session().
        The unattended collect runs the same steps as separate tasks.
        Raises when a scan finds no spots.
        """
        try:
            if not self.run_grid_scan():
                raise RuntimeError("X-ray centring: no spots in the grid scan")

            self.emit('xcentringInfo', 'running', 'Helical phase')
            for i in range(self.nb_helical_scans):
                if not self.run_line_scan(i):
                    raise RuntimeError("X-ray centring: no spots in line scan %d" % (i + 1))

            self.finalize_centring()
        finally:
            self.flag_is_centring = False

    def execute(self):
        """X-ray centring task: centre the sample on the grid the user drew."""
        model = self._queue_entry.get_data_model()
        grid = HWR.beamline.sample_view.get_shape(model.shape)
        if grid is None:
            raise RuntimeError("X-ray centring: grid %s not found" % model.shape)
        self.begin_centring_session(model.path_template.get_prefix(), grid=grid)
        self.do_xcentring()
        # Back to the camera, with its light, to show the centred sample
        self.go_to_sampleview()

    def run_grid_scan(self):
        """Run the 2D mesh scan + analysis and move to the best mesh position.

        Mesh half of the legacy do_xcentring. Sets self.found_spots and seeds
        the PHI/Y accumulators for the line scans. Returns True if mesh spots
        were found (or only_helical is set), False otherwise. Run by the
        grid scan task after begin_centring_session().
        """
        if not self.only_helical:
            self.emit('xcentringInfo', 'running', 'Running mesh scan')
            t0 = time.time()
            self.run_mesh()
            self.minidiff.wait_device_ready(timeout=20)
            self.zero_sgonaxis()
            log.info(
                "[UC-time] grid: mesh %.1f s (%d images, %.3f s each)",
                time.time() - t0, self.mesh_nb_lines * self.mesh_img_per_line,
                self.mesh_exptime,
            )
            t0 = time.time()
            x, y, spots = self.do_mesh_analysis()
            log.info("[UC-time] grid: spot finding %.1f s", time.time() - t0)
            if self.fig:
                t0 = time.time()
                self.mesh_heatmap_report(self.ax_snap[0], self.ax_heat[0], spots)
                log.info("[UC-time] grid: heatmap report %.1f s", time.time() - t0)
            self.show_spots_on_shape(self.mesh_grid, spots)

            if None in [x, y]:
                self.emit('xcentringInfo', 'running', 'No result from mesh analysis')
                self.found_spots = False
                return False

            self.found_spots = True
            log.debug('PX1XrayCentring  obtaining mesh results x / y = %s / %s' % (x, y))
            self.emit('xcentringInfo', 'running', 'Moving to best position. x=%s/y=%s' % (x, y))
            self.move_best_position(omega=self.omega_saved)

        # save positions for centre calculation and seed the accumulators
        self.x_saved = self.phiy_mot.get_position()
        self.Y = [0.0]  # distance from center; we are at center
        self.current_x = self.phiy_mot.get_position()
        self.current_y = self.current_sampy = self.sampy_mot.get_position()
        self.current_z = self.current_sampx = self.sampx_mot.get_position()
        self.current_omega = self.omega_mot.get_position()
        self.PHI = [self.omega_saved]

        self.log_msg("positions after mesh are xOffset=%3.4f, yOffset=%3.4f, zOffset=%3.4f" %
                     (self.current_x, self.current_y, self.current_z))
        self.log_msg("helical0 (mesh) / omega %3.4f" % (self.current_omega))
        return True

    def run_line_scan(self, index):
        """Run one helical (line) scan + analysis and accumulate its result.

        One iteration of the legacy helical loop, for a fixed scan index
        (0-based). Appends to self.PHI / self.Y and fills the report slot
        index+1. Returns True if spots were found; otherwise sets
        self.found_spots = False and returns False. Run by a line scan task.
        """
        self.emit('xcentringInfo', 'running', 'Running helical scan %s' % (index + 1))
        omega = self.omega_saved + self.omega_relative * (index + 1)

        t0 = time.time()
        self.run_helical(omega, index + 1)
        # Drawn on the line about to be scanned, before the scan
        self.lines.append(self.add_line(index, omega))
        self.graphics_manager_hwo.emit("shapesChanged")
        self._run_collect_server("helical %d" % (index + 1))
        log.info("[UC-time] line %d: scan %.1f s", index + 1, time.time() - t0)
        # Grid and line projected at the same omega: both locked on the
        # sample, the line must fall inside the grid's projected height
        log.info(
            "[UC] line %d at omega %.1f: grid y %s, line y %s", index + 1,
            self.omega_mot.get_position(),
            *(
                ["%.0f" % self.minidiff.motor_positions_to_screen(cp.as_dict())[1]
                 for cp in shape.cp_list]
                for shape in (self.mesh_grid, self.lines[-1])
            ),
        )
        t0 = time.time()
        best_y, spots = self.do_helical_analysis(index)
        log.info("[UC-time] line %d: spot finding %.1f s", index + 1, time.time() - t0)

        # 0.0 is a valid result (peak on the axis); only None means no spots.
        if best_y is None:
            self.emit('xcentringInfo', 'running', 'No spots in helical analysis')
            self.found_spots = False
            return False
        self.found_spots = True

        self.PHI.append(omega)
        self.Y.append(best_y)

        self.emit('xcentringInfo', 'running', '  / best Y found at %s' % best_y)
        self.log_msg("helical%d        / omega %3.4f / best_y %s (pixels)" % (index + 1, omega, best_y))

        if self.fig:
            self.helical_heatmap_report(
                self.ax_snap[index + 1], self.ax_heat[index + 1], index, spots
            )
        if index < len(self.lines):
            self.show_spots_on_shape(self.lines[index], spots)
        return True

    def finalize_centring(self):
        """Fit the accumulated mesh+helical results, move to the centred
        position, register it, and save the report.

        Tail of the legacy do_xcentring. Needs self.PHI / self.Y accumulated by
        run_grid_scan + run_line_scan. Run by the finalize centring task after
        the line scans.
        """
        self.emit('xcentringInfo', 'running', 'Calculating centred position')
        cpos = self.calculate_center()
        self.emit('xcentringInfo', 'running', 'Moving motors to %s' % str(cpos))
        self.move_motors(cpos)
        self.emit('xcentringInfo', 'running', 'Registering centered position')
        self.register_center_position(cpos)
        shapes = self.graphics_manager_hwo.get_shapes()
        log.info(
            "[UC] overlay: %d shapes on the sample view (%s)",
            len(shapes), ", ".join(shape.id for shape in shapes),
        )
        self.flag_is_centring = False
        if not self.only_helical and self.fig:
            self.fig.savefig(self.report_image)

        self.finish_centring()
        self.smargon_hwo.wait_ready()



    def zero_sgonaxis(self):
        log.debug("ZEROing sgonaxis axis")
        self.log_msg("ZEROing sgonaxis axis")
        # One gated command for the three axes, waited until settled. These
        # used to be three raw writes to the device, outside the gate.
        self.smargon_hwo.move_motors({"x": 0.0, "y": 0.0, "z": 0.0}, wait=True)
        self.log_msg("ZEROing done x=%3.4f, y=%3.4f, z=%3.4f " % tuple(
            self.smargon_hwo.get_position(axis) for axis in ("x", "y", "z")
        ))

    def close_report_display(self):
        if self.proc_display:
            try:
                # os.killpg(os.getpgid(self.proc_display.pid), signal.SIGTERM)
                self.proc_display.terminate()
            except:
                log.debug("Cannot kill process %d" % self.proc_display.pid)
                pass

    def calculate_center(self):
        self.log_msg("CALCULATE center (fit)")

        self.log_msg("   with PHIs: %s" % str(self.PHI))
        self.log_msg("          Ys: %s" % str(self.Y))

        PhiCamera = 90

        phis = [ math.radians(phi+PhiCamera) for phi in self.PHI ]
        n_points = len(phis)
        r, a, offset = self.multi_point_centre(np.array(self.Y), np.array(phis))

        dx = -r * np.sin(a)
        dy = r * np.cos(a)

        self.log_msg("   result: ")
        self.log_msg("      dx= %3.4f, dy=%3.4f" % (dx,dy))

        sampx_pos = float(self.current_sampx + dx)
        sampy_pos = float(self.current_sampy + dy)

        kappa_pos = self.kappa_mot.get_position()
        kappaphi_pos = self.kappaphi_mot.get_position()

        centred_pos = {'phi': self.omega_saved,
                       'phiy': self.current_x,
                       'sampx': sampx_pos,
                       'sampy': sampy_pos,
                       'phiz':  sampy_pos,  # phiz is not used anyway
                       'kappa':  kappa_pos,
                       'kappa_phi':  kappaphi_pos}

        return centred_pos

    def print_current_positions(self, title="CURRENT"):
        omega_pos = self.omega_mot.get_position()
        phiy_pos = self.phiy_mot.get_position()
        sampy_pos = self.sampy_mot.get_position()
        sampx_pos = self.sampx_mot.get_position()

        self.log_msg("%s positions are:" % title)
        self.log_msg("    omega                = %5.3f" % omega_pos)
        self.log_msg("    x_offset (phiy mot)  = %5.3f" % phiy_pos)
        self.log_msg("    y_offset (sampy mot) = %5.3f" % sampy_pos)
        self.log_msg("    z_offset (sampx mot) = %5.3f" % sampx_pos)


    def print_center_positions(self, pos):
        self.log_msg("CENTERED position is: %s" % str(pos))

    def multi_point_centre(self, ys, phis):
        def fitfunc(p,x):
            return p[0]*np.sin(x+p[1]) + p[2]

        def errfunc(p,x,y):
            return fitfunc(p,x) - y

        p1, success = optimize.leastsq(errfunc, [1.0,0.0,0.0], args=(phis,ys))
        return p1

    # run functions
    def prepare(self, grid):
        """Set up the scans of the mesh grid begin_centring_session built."""
        self.set_base_directories()

        self.mesh_grid = grid
        # Screen position at the mesh omega, before any rotation moves it
        self.shape_coords = list(grid.screen_coord)

        self.best_position = None
        self.mesh_results = None
        self.snapshot_files = []
        self.fig = None

        self.save_current_pos()
        self.ps_y_saved, self.ps_z_saved = self.calc_pseudo(self.sampy_saved, self.sampx_saved, omega_pos=self.omega_saved)
        # calculate scene range in motor coordinates
        #self.scene_size = self.graphics_manager_hwo.get_scene_size_mm()

        self.left = self.phiy_saved + self.mesh_grid.width/2.0
        self.right = self.phiy_saved - self.mesh_grid.width/2.0


        self.top = self.ps_y_saved + self.mesh_grid.height/2.0
        self.bottom = self.ps_y_saved - self.mesh_grid.height/2.0
        self.total_range=[self.left, self.right, self.top, self.bottom]
        snapshot_0 = {'name': 'mesh', 'ps_y_saved': self.ps_y_saved, 'top': self.top, 'bottom': self.bottom, 'range': self.total_range }

        self.snapshot_info = [snapshot_0]

        for i in range(self.nb_helical_scans):
            omega = self.omega_saved +  self.omega_relative * (i+1)
            ps_y_saved, ps_z_saved = self.calc_pseudo(self.sampy_saved, self.sampx_saved, omega_pos=omega)
            top = ps_y_saved + self.mesh_grid.height/2.0
            bottom = ps_y_saved - self.mesh_grid.height/2.0
            total_range=[self.left, self.right, top, bottom]
            snapshot_info = {'name': 'helical%d' % (i+1),'ps_y_saved': ps_y_saved, 'top': top, 'bottom': bottom, 'range': total_range }
            self.snapshot_info.append(snapshot_info)

        for info in self.snapshot_info:
            log.debug("initial (pseudo) positions for %s:" % info['name'])
            log.debug("    ps_y_saved: %s" % info['ps_y_saved'])
            log.debug("    top: %s" % info['top'])
            log.debug("    bottom: %s" % info['bottom'])

        self.set_prefix(self.default_prefix)


        self.set_grid_and_continue()
        self.calculate_mesh()

        # Lock the grid on the plane the mesh scans: its corners from the mesh
        # program, as add_line builds the lines from the helical one. The
        # corners get_centred_point_from_coord gave the clicked rectangle
        # stayed on the camera plane when omega turned.
        corners = []
        for x, y in ((self.mesh_x_start, self.mesh_y_start), (self.mesh_x_end, self.mesh_y_end)):
            sampy, sampx = self.calc_y_z(y, self.ps_z_saved, omega_pos=self.omega_saved)
            corners.append(
                {"phi": self.omega_saved, "phiy": x, "sampy": sampy, "phiz": sampy, "sampx": sampx}
            )
        log.info(
            "[UC] grid corners: clicked %s -> scanned %s",
            [cp.as_dict() for cp in grid.cp_list], corners,
        )
        grid.move_to_mpos(corners)
        grid.cp_list[0].index = grid.name
        grid.update_position(self.minidiff.motor_positions_to_screen)
        self.graphics_manager_hwo.emit("shapesChanged")

        self.print_current_positions(title="INITIAL")
        self.fill_position_grid()

    def save_current_pos(self):
        self.omega_saved = self.omega_mot.get_position()
        self.phiy_saved = self.phiy_mot.get_position()
        self.sampy_saved = self.sampy_mot.get_position()
        self.sampx_saved = self.sampx_mot.get_position()

    def xcentring_restore(self):

        if self.omega_saved is None:
            return

        position_dict = {
           'xOffset':  self.phiy_saved,
           'yOffset':  self.sampy_saved,
           'zOffset':  self.sampx_saved,
           'omega':  self.omega_saved,
        }

        self.log_msg('RESTORING positions. Moving smargon to x=%s,y=%s,z=%s' % (self.phiy_saved,self.sampy_saved,self.sampx_saved))

        self.emit('xcentringInfo', 'running', 'restoring saved positions')
        self.smargon_hwo.move_motors(position_dict, wait=True)
        self.emit('xcentringInfo', 'finished', 'positions restored')
        self.moved = False

    def calculate_mesh(self):

        # pseudo y and z from motor positions
        #y_from_corner = self.mesh_y_interval_size / 2.0

        self.mesh_x_start = self.phiy_saved + self.mesh_dx_start
        self.mesh_x_end = self.phiy_saved + self.mesh_dx_end

        self.mesh_y_start = self.ps_y_saved + self.mesh_dy_start
        self.mesh_y_end = self.ps_y_saved + self.mesh_dy_end

        self.mesh_width = self.mesh_x_end - self.mesh_x_start
        self.mesh_height = self.mesh_y_end - self.mesh_y_start

        self.mesh_x_step = self.mesh_width / float(self.mesh_img_per_line)
        self.mesh_x_halfstep = self.mesh_x_step/2.0

        self.mesh_y_step = self.mesh_height / float(self.mesh_nb_lines)
        self.mesh_y_halfstep = self.mesh_y_step/2.0

        self.x_start, self.x_end = self.mesh_x_start, self.mesh_x_end

        first_y = self.mesh_y_start + self.mesh_y_halfstep # center of first line
        last_y = self.mesh_y_end - self.mesh_y_halfstep # center of last line

        self.y_start, self.z_start = self.calc_y_z(first_y, self.ps_z_saved, omega_pos=self.omega_saved)
        self.y_end, self.z_end = self.calc_y_z(last_y, self.ps_z_saved, omega_pos=self.omega_saved)

        return


    def fill_position_grid(self):
        # positions where the images are expected (at the center of each square)
        # Useing linespace with explicit point ocuonts to guarantee nb imgs = nb spots.shape
        self.x_positions = np.linspace (self.mesh_x_start + self.mesh_x_halfstep ,
                                         self.mesh_x_end - self.mesh_x_halfstep,
                                         self.mesh_img_per_line)
        self.y_positions = np.linspace (self.mesh_y_start + self.mesh_y_halfstep,
                                        self.mesh_y_end - self.mesh_y_halfstep,
                                        self.mesh_nb_lines)

        """
        self.x_positions = np.arange(self.mesh_x_start+self.mesh_x_halfstep, self.mesh_x_end, self.mesh_x_step)
        self.y_positions = np.arange(self.mesh_y_start+self.mesh_y_halfstep, self.mesh_y_end, self.mesh_y_step)
        """

        self.x_grid, self.y_grid = np.meshgrid(self.x_positions, self.y_positions)

        self.x_extended_pos = np.linspace(self.mesh_x_start+self.mesh_x_halfstep,
                                          self.mesh_x_end-self.mesh_x_halfstep,
                                          self.mesh_img_per_line * self.blur_repeat)

        self.y_extended_pos = np.linspace(self.mesh_y_start+self.mesh_y_halfstep,
                                          self.mesh_y_end-self.mesh_y_halfstep,
                                          self.mesh_nb_lines * self.blur_repeat)

        self.xe_grid, self.ye_grid = np.meshgrid(self.x_extended_pos, self.y_extended_pos)

    def run_mesh(self):
        self.emit('xcentringInfo', 'running', 'running mesh')
        # go_to_collect() itself waits for the phase; retry a bounded number
        # of times instead of looping (and sleeping) for ever.
        for _attempt in range(3):
            if self.testmode or self.is_collect_phase() or self.go_to_collect():
                break
        else:
            raise RuntimeError("PX1XrayCentring: supervisor never reached the collect phase")
        # The phase change may move the goniometer: the mesh would turn it back
        log.info("[UC] grid scan at omega %.2f, omega is %.2f", self.omega_saved, self.omega_mot.get_position())

        # program mesh
        self.log_msg("MESH - Programming collect device:")
        self.log_msg('     nTrigger:    %d' % (self.mesh_nb_lines))
        self.log_msg('     nimages:     %d' % (self.mesh_img_per_line))
        self.log_msg('     startAngle:  %3.4f ' % (self.omega_saved))
        self.log_msg('     meshStart: x=%3.4f / y=%3.4f / z=%3.4f ' % (self.mesh_x_start, self.y_start, self.z_start))
        self.log_msg('     meshEnd:   x=%3.4f / y=%3.4f / z=%3.4f ' % (self.mesh_x_end, self.y_end, self.z_end))
        self.log_msg('     exposurePeriod:  %3.4f ' % (self.mesh_exptime))
        self.log_msg('     imagePath:  %s' % self.get_base_directory())
        self.log_msg('     imageName:  %s ' % self.get_prefix())

        self.collect_dev.characterisation = False
        self.collect_dev.mesh = True
        self.collect_dev.helicalScan = False
        self.collect_dev.nTrigger = self.mesh_nb_lines
        self.collect_dev.nimages = self.mesh_img_per_line
        self.collect_dev.startAngle = nearest(self.omega_saved, self.omega_mot.get_position())
        self.collect_dev.meshStart = [float(x) for x in (self.mesh_x_start,self.y_start,self.z_start)]
        self.collect_dev.meshEnd = [float(x) for x in (self.mesh_x_end,self.y_end,self.z_end)]
        self.collect_dev.exposurePeriod = self.mesh_exptime
        self.collect_dev.imagePath = self.get_base_directory()
        self.collect_dev.imageName = self.get_prefix()

        self._run_collect_server("mesh")

    def run_helical(self, omega, scan_no):

        log.debug(" Running helical %s at omega: %s\n", scan_no, omega)

        self.set_prefix("xraycent_helical%02d" % scan_no)
        py_pos, pz_pos = self.calc_pseudo(self.current_y, self.current_z, omega )

        self.helical_y0 = py_pos
        self.helical_z0 = pz_pos

        log.debug(" at %s py_pos %s, pz_pos:  %s", omega, self.helical_y0, self.helical_z0)

        self.dy_start = -self.helical_y_extent / 2.0
        self.dy_end =  self.helical_y_extent / 2.0

        py_start = self.helical_y0 + self.dy_start
        py_end = self.helical_y0 + self.dy_end

        x_start = x_end = self.current_x
        y_start, z_start = self.calc_y_z(py_start, self.helical_z0, omega_pos=omega)
        y_end, z_end = self.calc_y_z(py_end, self.helical_z0, omega_pos=omega)

        start_pos = x_start, y_start, z_start
        end_pos = x_end, y_end, z_end
        # kept for the strip run_line_scan draws on this line
        self.helical_start, self.helical_end = start_pos, end_pos

        image_width = 1.0/self.helical_nimgs

        self.helical_y_deltas = np.arange(self.dy_start + self.helical_y_halfstep, self.dy_end, self.helical_y_step)

        self.log_msg("HELICAL coordinates are (in mm):")
        self.log_msg("       current xOffset (phiy).       %3.4f" % (self.current_x))
        self.log_msg("  Y:")
        self.log_msg("       current yOffset (sampy).       %3.4f" % (self.current_y))
        self.log_msg("       current zOffset (sampx).       %3.4f" % (self.current_z))
        self.log_msg("              current y screen.       %3.4f" % (self.helical_y0))
        self.log_msg("    Screen distance to center. Start: %3.4f, End: %3.4f (extent: %3.4f)" % (self.dy_start, self.dy_end, self.helical_y_extent))
        self.log_msg("     target screen vert_pos.   Start: %3.4f, End: %3.4f (height: %3.4f)" % (py_start, py_end, (py_end-py_start)))
        self.log_msg("       target  yOffset.        Start: %3.4f, End: %3.4f (  diff: %3.4f)" % (y_start, y_end, y_end - y_start))
        self.log_msg("       current zOffset (sampx).       %3.4f" % (self.current_z))
        self.log_msg("       target  zOffset.        Start: %3.4f, End: %3.4f (  diff: %3.4f)" % (z_start, z_end, z_end - z_start))
        self.log_msg("")
        self.log_msg("  Y deltas for images are:")
        self.log_msg("%s" % str(self.helical_y_deltas))


        # just for report
        self.helical_visual_positions = self.helical_y_deltas + py_pos
        self.helical_visual_start = py_pos - self.helical_y_extent / 2.0
        self.helical_visual_end = py_pos + self.helical_y_extent / 2.0
        self.helical_visual_height = self.helical_y_extent
        #
        self.collect_dev.characterisation = False
        self.collect_dev.mesh = False
        self.collect_dev.helicalScan = True
        self.collect_dev.startAngle = nearest(omega, self.omega_mot.get_position())
        self.collect_dev.helicalStart = start_pos
        self.collect_dev.helicalEnd = end_pos
        self.collect_dev.imageWidth = image_width
        self.collect_dev.nimages = self.helical_nimgs
        self.collect_dev.exposurePeriod = self.helical_exptime
        self.collect_dev.imagePath = self.get_base_directory()
        self.collect_dev.imageName = self.get_prefix()
        #
        self.log_msg("HELICAL - Programming collect device:")
        self.log_msg("          omega:  %3.4f" % self.collect_dev.startAngle)
        self.log_msg("          start:  %s" % str(self.collect_dev.helicalStart))
        self.log_msg("            end:  %s" % str(self.collect_dev.helicalEnd))
        self.log_msg("          nimgs:  %d" % self.collect_dev.nimages)
        self.log_msg("     imageWidth:  %d" % self.collect_dev.imageWidth)
        self.log_msg(" exposurePeriod:  %d" % self.collect_dev.exposurePeriod)

    collect_start_timeout = 10  # s for the collect server to report RUNNING

    def _collect_state(self):
        # Read the device, not the polled channel: right after start() the
        # channel can still hold the state from before it.
        try:
            return str(self.collect_dev.State())
        except Exception:
            return str(self.collect_state_chan.get_value())

    def _run_collect_server(self, what, timeout=480):
        """Run a programmed scan on the collect server as one goniometer procedure.

        The collect server drives the Smargon itself; holding the gate from
        prepareCollect to the end of the scan keeps every other command off
        the goniometer meanwhile, and the procedure only ends once the
        Smargon has settled. The end of the scan is the collect server
        leaving RUNNING - after it was seen entering it, so a state read just
        after start() cannot pass for the end.
        """
        # The axes the scan moves, before and after: the overlay follows
        # xOffset/yOffset/zOffset + x/y/z (PX1MiniDiff.motor_positions_to_screen)
        axes = ("xOffset", "yOffset", "zOffset", "x", "y", "z")
        log.info("[UC] %s axes before: %s", what, ", ".join(
            "%s=%.4f" % (a, self.smargon_hwo.get_position(a)) for a in axes))
        with self.smargon_hwo.procedure(what):
            self.collect_dev.prepareCollect()
            self.collect_dev.start()
            started = wait_until(
                lambda: self._collect_state() in ("MOVING", "RUNNING"),
                self.collect_start_timeout,
                what="collect server running (%s)" % what,
            )
            if not started:
                log.warning("[UC] %s: collect server never reported RUNNING", what)
            if not wait_until(
                lambda: self._collect_state() not in ("MOVING", "RUNNING"),
                timeout,
                what="collect server done (%s)" % what,
            ):
                raise RuntimeError("PX1XrayCentring: %s did not end in %s s" % (what, timeout))
            # A scan the server refused or broke off ends here, not as missing
            # data files for the spot finding to trip over later
            state = self._collect_state()
            if state in ("FAULT", "ALARM"):
                try:
                    status = self.collect_dev.Status()
                except Exception:
                    status = "status unavailable"
                raise RuntimeError(
                    "PX1XrayCentring: %s ended with the collect server in %s: %s"
                    % (what, state, status)
                )
        log.info("[UC] %s axes after: %s", what, ", ".join(
            "%s=%.4f" % (a, self.smargon_hwo.get_position(a)) for a in axes))

    def wait_collect_ready(self,timeout=480):
        t0 = time.time()
        while self.is_running():
            elapsed = time.time() - t0
            if elapsed > timeout:
                break
            # log.debug('COLLECT IS RUNNING')
            gevent.sleep(0.5)

    def is_running(self):
        state = str(self.collect_state_chan.get_value())
        if state in ["MOVING", "RUNNING"]:
             return True
        else:
             logging.getLogger("HWR").debug("COLLECT IS NOT RUNNING. IT IS %s" % state)
             return False

    def do_mesh_analysis(self):
        log.debug('PX1XrayCentring - triggering do_mesh_analysis. %s', self.testmode and "SIMULATED" or "")

        self.emit('xcentringInfo', 'running', 'Analyzing mesh data')

        if self.testmode:
            output_dir = os.path.dirname(__file__)
            log_filename = os.path.join(output_dir, 'log_report.txt')

        else:
            output_dir = self.get_process_directory()
            log_filename = os.path.join(output_dir, f"{self.processing_method}.find_spots.log")
            print(f"Processing method {self.processing_method}")


            self.run_dozor(log_filename) if self.processing_method == "dozor" else self.run_dials(log_filename)

        output_dir = self.get_process_directory()
        log.debug("PX1XrayCentring - proces directory is %s" % output_dir)
        meshlog_filename = "%s_mesh" % os.path.basename(log_filename)
        copyfile(log_filename, os.path.join(output_dir, meshlog_filename))
        spots = self.get_spots_array(log_filename, self.mesh_img_per_line, self.mesh_nb_lines)

        log.debug('PX1XrayCentring - getting reshaped array of spots : \n%s' % spots)


        self.log_msg('spots are: %s' % str(spots))

        spots_e = np.repeat(np.repeat(spots, self.blur_repeat, axis=0), self.blur_repeat, axis=1)
        blurred = gaussian_filter(spots_e,sigma=self.sigma)

        max_value = spots.max()
        index_max = np.unravel_index(spots.argmax(),spots.shape)

        bmax_value = np.max(blurred)
        bmax_idx = np.unravel_index(np.argmax(blurred), blurred.shape)

        self.log_msg('   max_value: %s' % max_value)
        self.log_msg('   index_max: %s' % str(index_max))

        if max_value < self.minspots:
            log.debug('PX1XrayCentring / data analysis done. not enough spots to consider data')
            self.x_best = None
            self.y_best = None
        elif index_max is not None:
            self.xs_best = self.x_grid[index_max]
            self.ys_best = self.y_grid[index_max]

            self.xg_best = self.xe_grid[bmax_idx]
            self.yg_best = self.ye_grid[bmax_idx]

            self.x_best = self.xg_best
            self.y_best = self.yg_best
            log.debug('PX1XrayCentring / data analysis done. best position is x=%s, y=%s' % (self.x_best, self.y_best))
            log.debug('      with gaussian_filter best position is x=%s, y=%s' % (self.xg_best, self.yg_best))
            log.debug('   without gaussian_filter best position is x=%s, y=%s' % (self.xs_best, self.ys_best))
        else:
            self.x_best = None
            self.y_best = None
            log.debug('PX1XrayCentring / data analysis done. cannot find best position')

        self.log_msg('    pos x: %s' % self.x_grid[index_max])
        self.log_msg('    pos y: %s' % (self.y_grid[index_max] + self.mesh_y_halfstep))

        self.log_msg('data analysis done. best position is x=%s, y=%s' % (self.x_best, self.y_best))

        log.debug('showing heat map')
        log.debug('saving image')
        return self.x_best, self.y_best, spots

    def do_helical_analysis(self, i):
        log.debug('triggering helical data analysis. %s', self.testmode and "SIMULATED" or "")
        self.emit('xcentringInfo', 'running', 'Analyzing helical data')

        # run the analysis
        if self.testmode:
            output_dir = os.path.dirname(__file__)
            log_filename = os.path.join(output_dir, 'dozor.find_spots.log')
        else:
            output_dir = self.get_process_directory()
            log_filename = os.path.join(output_dir, f"{self.processing_method}.find_spots.log")

        self.run_dozor(log_filename) if self.processing_method == "dozor" else self.run_dials(log_filename)

        output_dir = self.get_process_directory()
        helical_log_filename = "%s_helical_%s" % (os.path.basename(log_filename), i)
        copyfile(log_filename, os.path.join(output_dir, helical_log_filename))

        # now this is a line. just get the list with spot numbers
        spots = self.get_spots(log_filename, helical=True)

        if self.testmode:
            spots = 10*spots

        max_value = spots.max()


        # find index and pseudo y for best value
        if max_value < self.minspots:
            py_max = None
        else:
            if self.testmode:
                idx_max = int(len(spots)/2.0)
                py_max = self.helical_y_deltas[idx_max]
            else:
                idx_max = spots.argmax()
                py_max = self.helical_y_deltas[idx_max]
                log.debug(" - helical analysis result before: %s" % py_max)
                py_max = self.calc_filtered_com(self.helical_y_deltas,  spots)
                log.debug(" - helical analysis result after: %s" % py_max)

        return py_max, spots

    def calc_filtered_com(self, x, y, high_pass=0.75):
        f_value = y.max() * high_pass
        y = copy.copy(y)
        y[y<f_value] = 0
        com = (x*y).sum() / y.sum()
        return com

    def move_best_position(self,omega):
        if None in (self.x_best, self.y_best):
            return
        self.move_x_y(self.x_best, self.y_best, omega)

    def move_x_y(self,x,y, omega):

        log.debug('PX1XrayCentring / moving to X=%s,Y=%s' % (x,y))

        x_target = x
        y_target, z_target = self.calc_y_z(y, self.ps_z_saved, omega_pos=omega)

        position_dict = {
           'xOffset':  x_target,
           'yOffset':  y_target,
           'zOffset':  z_target,
        }

        log.debug('PX1XrayCentring / moving smargon to x=%s,y=%s,z=%s' % (x_target,y_target,z_target))
        self.log_msg('moving smargon to xOffset=%3.4f, yOffset=%3.4f, zOffset=%3.4f' % (x_target,y_target,z_target))
        self.smargon_hwo.move_motors(position_dict, wait=True)

    def move_motors(self, position_dict):
        # One gated command (see PX1MiniDiff.move_motors), waited until
        # settled; role names as keys.
        self.minidiff.move_motors(dict(position_dict))

    def calc_pseudo(self, y, z, omega_pos=None):

        if omega_pos is None:
            omega_pos = self.omega_mot.get_position()

        omega = math.radians(omega_pos)

        py =  y*math.cos(omega) + z*math.sin(omega)
        pz =  -y*math.sin(omega) + z*math.cos(omega)

        return py,pz

    def calc_y_z(self, ypseudo, zpseudo, omega_pos=None):
        """ normally we want z to be zero """
        if omega_pos is None:
            omega_pos = self.omega_mot.get_position()

        omega = math.radians(omega_pos)

        log.debug('calc_y_z - getting values for omega %s', omega)
        y = ypseudo * math.cos(omega) - zpseudo*math.sin(omega)
        z = + ypseudo * math.sin(omega) + zpseudo*math.cos(omega)

        log.debug('   pseudo y,z %3.4f, %3.4f', ypseudo, zpseudo)
        log.debug('     real y,z %3.4f, %3.4f', y, z)


        return y,z

    def register_center_position(self, cpos):
        centring_status = {}

        centring_state = 'success'
        centring_status['motors'] = cpos

        self.emit('xcentringInfo', 'running', 'Registering point with Graphics Manager')
        self.create_centring_point(centring_state, centring_status)

    def create_centring_point(self, centring_state, centring_status, emit=True):
        """Creates a new centring position and adds it to graphics point.

        :param centring_state:
        :type centring_state: str
        :param centring_status: dictionary with motor pos and etc
        :type centring_status: dict
        :emits: centringInProgress
        """
        from mxcubecore.model import queue_model_objects
        p_dict = {}

        if "motors" in centring_status and "extraMotors" in centring_status:

            p_dict = dict(centring_status["motors"], **centring_status["extraMotors"])
        elif "motors" in centring_status:
            p_dict = dict(centring_status["motors"])

        self.emit("centringInProgress", False)
        if p_dict:
            p_dict["beam_x"] = self.mesh_grid.beam_pos[0]
            p_dict["beam_y"] = self.mesh_grid.beam_pos[1]
            p_dict["zoom"] = HWR.beamline.diffractometer.zoom.get_value()
            cpos = queue_model_objects.CentredPosition(p_dict)


            screen_pos = HWR.beamline.diffractometer.motor_positions_to_screen(
                cpos.as_dict()
            )
            #screen_coords = HWR.beamline.diffractometer.motor_positions_to_screen(cpos)
            # this list might be completly useless hereà
            mpos_list = [v for v in cpos.as_dict().values()]

            point = self.graphics_manager_hwo.add_shape_from_mpos([cpos.as_dict()], screen_pos ,"P")
            self.graphics_manager_hwo.add_shape(point)
            self.graphics_manager_hwo.emit("shapesChanged")
            #cpos.set_index(point.index)
            return point



    def finish_centring(self):
        if self.moved:
            self.emit('xcentringInfo', 'done', 'Centring finished')
        else:
            self.emit('xcentringInfo', 'finished', 'Centring finished')
        #This is a good plce to add a while not ready --> Sleap 2 or wait_ready
        self.wait_envready()

    def command_failure(self):
        return False

#####
# COMMENTED OUT BY LEO ON 2020-07-20 TO CHECK BEHAVIOUR
#        self.sgonaxis_dev.velocity = self.default_velocity
#####
        self.emit('xcentringFinished')
        log.debug('Centring done. all finished')

    def get_base_project_directory(self, dirname):
        """
        extract project base from dirname
           keep the first '5' path components for example:

           from:
             /data4/proxima1-soleil/2019_Run3/2019-05-30/20170814/RAW_DATA/AR
           extract:
             /data4/proxima1-soleil/2019_Run3/2019-05-30/20170814
        """
        path_c = dirname.split(os.sep)
        if len(path_c) >= 6:
            proj_dir = os.sep.join(path_c[:6])
        else:
            proj_dir = dirname
        return proj_dir

    def prepare_base_project_directory(self, project_dir):
        ret, msg = self.createdir_client.create(project_dir)

        if ret:
            log.debug("     - base project directory created.")
        else:
            log.debug("     - base project directory error: %s" % msg)

        return ret,msg

    def create_checkdir(self,directory):

        if not os.path.exists(directory):
            log.debug('PX1XrayCentring / creating process directory %s' % directory)

            basedir = self.get_base_project_directory(directory)
            ret,msg = self.prepare_base_project_directory(basedir)

            if not ret:
                self.errmsg = 'Cannot create base directory for xray_centring %s' % basedir
                raise Exception(self.errmsg)
            else:
                log.debug("Directory %s created" % basedir)

            try:
                os.makedirs(directory)
                os.system("chmod 777 %s" % directory)
            except OSError as e:
                if e != errno.EEXIST:
                    import traceback
                    log.debug(traceback.format_exc())
                    self.errmsg = 'Cannot create process directory for dials'
                    raise Exception(self.errmsg)
        else:
            log.info('PX1XrayCentring - directory already exists %s' % directory)


    def set_base_directories(self):
        self.set_prefix(self.default_prefix)
        dtime = datetime.now()
        dtime_str = '{0.year}{0.month:02d}{0.day:02d}_{0.hour:02d}{0.minute:02d}'.format(dtime)

        samplename = (
            self.sample_prefix
            or HWR.beamline.collect.current_dc_parameters["fileinfo"]["prefix"]
        )
        log.debug(f"SAMPLE name used in setting base directories {samplename}")
        dirname = '%s_%s_%s' % (self.get_prefix(), samplename, dtime_str)
        log.debug(f"base directories dirname is :  {dirname}")
        base_directory = self.session_hwo.get_image_directory("")
        output_directory = self.session_hwo.get_archive_directory()

        if not self.groupname:
            self.groupname = "xraycent"

        base_directory = os.path.join(base_directory, self.groupname, dirname)
        output_directory = os.path.join(output_directory, self.groupname, dirname)

        self.set_base_directory(base_directory)
        self.set_process_directory(output_directory)

        self.report_image = os.path.join(output_directory, 'report_xraycent.png')
        self.filename_mesh = os.path.join(output_directory, 'mesh_only.png')
        self.log_file = os.path.join(output_directory, 'log_report.txt')



    def set_base_directory(self,directory):
        log.debug("PX1XrayCentring - setting base directory to be %s" % directory)

        self.create_checkdir(directory)
        self.base_directory = directory

    def set_process_directory(self, directory):
        log.debug("PX1XrayCentring - setting process directory to %s" % directory)
        self.create_checkdir(directory)
        self.process_directory = directory


    def get_base_directory(self):
        log.debug('PX1XrayCentring - returning the base directory : %s' % self.base_directory)
        return self.base_directory

    def get_process_directory(self):
        log.debug('PX1XrayCentring - returning the process directory : %s' % self.process_directory)
        return self.process_directory

    #
    # Supporting actions
    #
    def collect_snapshots(self, output_directory):
        """The report's pictures at the mesh's and the line scans' angles.

        Omega does not turn: the mesh's is taken now, the line scans' come
        from the 360° scan of the optical centring, none without it.
        """
        for i in range(self.nb_helical_scans + 1):
            turn = self.omega_relative * i
            filename = os.path.join(output_directory, '%s_snapshot_%d.jpg' % (self.get_prefix(), turn))
            if i == 0:
                self.save_snapshot(filename)
            else:
                picture = self.minidiff.scan_picture(self.omega_saved + turn)
                if picture is None or not cv2.imwrite(filename, picture):
                    filename = None
            self.snapshot_files.append(filename)

    def save_snapshot(self, filename):
        self.minidiff.takePictureAnalysis(path=filename)
        log.debug("PX1Collect:  - snapshot saved to %s" % filename)

    def is_sampleview_phase(self):
        return self.px1env_hwo.is_phase_visu_sample()

    def go_to_sampleview(self, timeout=180):
        self.px1env_hwo.goto_sample_view_phase()

        t0 = time.time()
        while True:
            env_state = self.px1env_hwo.get_state()
            if env_state != "RUNNING" and self.is_sampleview_phase():
                break
            if time.time() - t0 > timeout:
                log.debug("PX1XrayCentring: timeout sending supervisor to sample view phase")
                break
            gevent.sleep(0.5)

        self.lightarm_hwo._adjust_light_level()
        return self.is_sampleview_phase()

    def wait_envready(self,timeout=40):
        start_time = time.time()
        while self.px1env_hwo.is_busy():
            print(f"Waining env ready ..... state : {self.px1env_hwo.get_state()}")
            gevent.sleep(0.5)
            if time.time() - start_time > timeout:
                log.debug("PX1XrayCentring: timeout sending supervisor to sample view phase")
                return False
        return True

    def is_collect_phase(self):
        return self.px1env_hwo.is_phase_collect()

    def go_to_collect(self, timeout=180):
        if self.testmode:
            return

        self.px1env_hwo.goto_collect_phase()

        t0 = time.time()
        while True:
            env_state = self.px1env_hwo.get_state()
            if env_state != "RUNNING" and self.is_collect_phase():
                break
            if time.time() - t0 > timeout:
                logging.getLogger("HWR").debug("PX1XrayCent: timeout sending supervisor to collect phase")
                break
            gevent.sleep(0.5)

        return self.px1env_hwo.is_phase_collect()

    ###  supporting actions end

    #
    # Dials results
    #
    def run_dozor (self, dozor_log_file):
        #self.graphics_manager_hwo.stop_stream()
        log.debug('PX1XrayCentring - triggering run_dozor function')
        output_dir = self.get_process_directory()
        #dozor_cmd = "/home/experiences/proxima1/com-proxima1/progs/dozor_offline.sh"
        master_file = os.path.join(self.get_base_directory(), "%s_master.h5" % self.get_prefix())
        username = self.session_hwo.get_ssh_name()
        log.debug('PX1XrayCentring - username is:%s.' % username)
        if not username:
            username = "com-proxima1"
        #os.mkdir(f"{output_dir}/dozor.log")
        #dozor_cmd = 'cd %s ; %s %s %s' % (output_dir, dozor_cmd,"-m", master_file)
        #dozor_cmd = f'python /home/experiences/proxima1/com-proxima1/progs/pydozor_libs/dozor_offline2.py  -c 5  -n 128'

        dozor_cmd = ['export LD_LIBRARY_PATH=$LD_LIBRARY_PATH:/home/experiences/proxima1/com-proxima1/progs/dozor']
        dozor_cmd.append('export PYTHONPATH=$PYTHONPATH:/home/experiences/proxima1/com-proxima1/progs/pydozor_libs')
        dozor_cmd.append(f'python /home/experiences/proxima1/com-proxima1/progs/pydozor_libs/dozor_offline2.py -c 5  -n 128 -o {output_dir} -m {master_file}')
        dozor_cmd = ";".join(dozor_cmd)

        # The master links one data file per block of images; the last ones
        # can still be on their way to disk when the scan ends
        missing = []

        def data_files_readable():
            with h5py.File(master_file, "r") as master:
                data = master["/entry/data"]
                missing[:] = []
                for name in data:
                    try:
                        data[name]
                    except KeyError:
                        missing.append(data.get(name, getlink=True).filename)
                return not missing

        if not wait_until(data_files_readable, 30, period=0.5, what="data files of %s" % master_file):
            self.emit('xcentringInfo', 'error', 'mesh data files not readable')
            raise RuntimeError(
                "PX1XrayCentring - data files of %s not readable: %s"
                % (master_file, ", ".join(missing) or "master not readable")
            )

        log.debug('PX1XrayCentring - sending subprocess command for dozor processing')
        log.debug('      command is: \n%s' % dozor_cmd)
        result = subprocess.run(dozor_cmd, shell=True, capture_output=True, text=True)
        if result.returncode != 0:
            self.emit('xcentringInfo', 'error', 'dozor failed')
            raise RuntimeError(
                "PX1XrayCentring - dozor exited with %s: %s"
                % (result.returncode, result.stderr.strip()[-2000:])
            )

        # wait for result file to appear on disk
        t0 = time.time()

        while not os.path.exists(dozor_log_file):
            # check for NFS cache refresh
            os.system('touch %s' % output_dir)
            gevent.sleep(0.25)
            elapsed = time.time() - t0
            if elapsed > 50.0:
                self.emit('xcentringInfo', 'error', 'timeout (%3.2f secs) waiting for analysis results. aborting' % elapsed)
                raise Exception("PX1XrayCentring - timeout waiting for dozor log file (%s)" % elapsed)
        #self.graphics_manager_hwo.start_stream()


    def run_dials(self, log_filename):
        log.debug('PX1XrayCentring - triggering run_dials function')
        print("DIALS called !!!!!!!!!!!!!!!!!!!!!! ")
        output_dir = self.get_process_directory()
        dials_cmd = "/usr/local/dials-v3-23-0/build/bin/dials.find_spots"
        dials_options = 'shoebox=False per_image_statistics=True spotfinder.filter.ice_rings.filter=True nproc=244 '

        master_file = os.path.join(self.get_base_directory(), "%s_master.h5" % self.get_prefix())

        username = self.session_hwo.get_ssh_name()
        # DEBUT- PIERRE L. 2021-02-21
        log.debug('PX1XrayCentring - username is:%s.' % username)
        if not username:
            username = "com-proxima1"
        # FIN- PIERRE L. 2021-02-21
        dials_cmd = 'cd %s ; %s %s %s' % (output_dir, dials_cmd, dials_options, master_file)
        log.debug('PX1XrayCentring - sending subprocess command for dials processing')
        log.debug('      command is: \n%s' % dials_cmd)
        if subprocess.call(dials_cmd, shell=True) != 0:
            self.emit('xcentringInfo', 'error', 'dials failed')
            raise RuntimeError("PX1XrayCentring - dials.find_spots failed on %s" % master_file)

        # wait for result file to appear on disk
        t0 = time.time()

        while not os.path.exists(log_filename):
            # check for NFS cache refresh
            os.system('touch %s' % output_dir)
            gevent.sleep(0.25)
            elapsed = time.time() - t0
            if elapsed > 120.0:
                self.emit('xcentringInfo', 'error', 'timeout (%3.2f secs) waiting for analysis results. aborting' % elapsed)
                raise Exception("PX1XrayCentring - timeout waiting for dials log file (%s)" % elapsed)
                return

    # Doesn't have much to do with dials
    def get_spots(self, filename, columns=(1,), helical=False):
# two dials formats are supported
#      OLD
#----------------------------------------------------
#| image | #spots | #spots_no_ice | total_intensity |
#----------------------------------------------------
#| 1     | 0      | 0             | 0               |

#      NEW
#  16.2: +---------+----------+-----------------+-------------------+
#        |   image |   #spots |   #spots_no_ice |   total_intensity |
#        |---------+----------+-----------------+-------------------|
#        |       1 |        0 |               0 |                 0 |
#

        log.debug('PX1XrayCentring - triggering get_spots function')
        log.debug('\nHere is the filename : %s\n\n', filename)
        buff = open(filename).read()

        cursor = 0

        # search for first line starting with |
        #   old format:   "|   image |   #spots |    [...] "
        #   new format:   "         |   image |   #spots |    [...]"

        mat=re.search("^[ \t]*\|",buff[cursor:], re.DOTALL | re.MULTILINE)
        cursor += mat.end()

        # search for second line starting with |
        #   old format:   "| 1     | 0      | 0    [...]"
        #   new format    "     |---------+---- [...]"
        mat=re.search("^[\ \t]*\|",buff[cursor:], re.DOTALL | re.MULTILINE)
        cursor += mat.end()

        if buff[cursor+1:cursor+2] == '-':
        # if second | is followed by a - we are in new dials format.
        #    then search for a third | line
        #    new format:   "         |   image |   #spots |    [...]"
            log.debug(f"loading {self.processing_method} file with new format")
            mat=re.search("^[\ \t]*\|",buff[cursor:], re.DOTALL | re.MULTILINE)
            cursor += mat.end()
        else:
            log.debug(f"loading {self.processing_method} file with old format")

        block_starts = cursor
        # search for last line of table
        #   old format "------------[..]"
        #   new format "     +--------+----[..]"
        mat=re.search("^\s*\+*\-{7}", buff[cursor:], re.DOTALL | re.MULTILINE)

        cursor = cursor + mat.start()

        block_ends = cursor
        buff = buff[block_starts:block_ends]
        buff = buff.strip()
        buff = buff.replace('|','')

        arr = np.loadtxt(io.BytesIO(buff.encode()), usecols=columns)
        return arr

    def get_spots_array(self, filename, nbimages, nblines, columns=(1,)):
        log.debug('PX1XrayCentring - triggering get_spots_array function')
        log.debug('           filename : %s' % filename)
        log.debug('           nbimages : %s' % nbimages)
        log.debug('            nblines : %s' % nblines)

        spots = self.get_spots(filename, columns=(1,))

        """if self.testmode: # get only as many as we need
            spots = spots[:nbimages*nblines]
            spots = 10*spots # to have enough number of spots"""

        log.debug('              spots : \n%s' % spots)

        return spots.reshape((nblines, nbimages))

    def prepare_report(self):
        self.fig = plt.figure()
        self.fig.set_size_inches(10,7)

        ax1 = plt.subplot2grid((2,10), (0,0), colspan=5) # snap0
        ax2 = plt.subplot2grid((2,10), (0,5), colspan=5) # mesh
        ax3 = plt.subplot2grid((2,10), (1,0), colspan=3) # snap1
        ax4 = plt.subplot2grid((2,10), (1,3), colspan=1) # heli1
        ax4.yaxis.tick_right()
        ax5 = plt.subplot2grid((2,10), (1,5), colspan=3) # snap2
        ax6 = plt.subplot2grid((2,10), (1,8), colspan=1) # heli2
        ax6.yaxis.tick_right()
        plt.subplots_adjust(wspace=0.4, hspace=0.4)

        self.fig.suptitle("Xray Centring report (%s) nb spots" % self.processing_method)

        self.ax_snap = [ax1,ax3,ax5]
        self.ax_heat = [ax2,ax4,ax6]

    def mesh_heatmap_report(self, axsnap, axheat, spots):

        self.emit('xcentringInfo', 'running', 'Creating heat map')

        xticks = [self.left, self.mesh_x_start, self.mesh_x_end, self.right]
        yticks = [self.top, self.mesh_y_start, self.mesh_y_end, self.bottom]

        xlabels = [ "%.3f" % label for label in xticks]
        ylabels = [ "%.3f" % label for label in yticks]

        axsnap.set_xticks(xticks)
        axsnap.set_yticks(yticks)
        axsnap.set_yticklabels(ylabels, fontsize=8)
        axsnap.set_xticklabels(xlabels, fontsize=8, rotation=30)

        self.show_grid(axsnap)
        self.show_spots(axsnap, spots)
        self.show_center(axsnap)

        axheat.set_title("mesh spots")

        xlabels = [ "%.3f" % label for label in self.x_positions]
        ylabels = [ "%.3f" % label for label in self.y_positions]

        axheat.set_xticks(self.x_positions)
        axheat.set_xticklabels(xlabels, fontsize=8, rotation=30)
        axheat.set_yticks(self.y_positions)
        axheat.set_yticklabels(ylabels, fontsize=8)

        self.show_grid(axheat)
        self.show_snapshot(axheat,0)
        axheat.axis([self.mesh_x_start, self.mesh_x_end,self.mesh_y_end,self.mesh_y_start])
        self.show_spots(axheat, spots, show_values=True)
        self.show_center(axheat)

        self.emit('xcentringInfo', 'running', '  / Saving IMG report to %s' % self.report_image)

        # ax0.cla()
        self.fig2, ax2_1 = plt.subplots(1, 1, figsize=(9,6))
        ax2_1.axis([self.mesh_x_start, self.mesh_x_end,self.mesh_y_end,self.mesh_y_start])
        self.show_grid(ax2_1)
        self.show_spots(ax2_1, spots)
        ax2_1.get_xaxis().set_visible(False)
        ax2_1.get_yaxis().set_visible(False)

        self.fig2.savefig(self.filename_mesh,bbox_inches='tight', pad_inches=0)

        #self.graphics_manager_hwo.set_xray_heatmap(self.filename_mesh)

        return

    def helical_heatmap_report(self, axsnap, axheat, helicalno, spots):
        # create a colormap to be used
        min_spots = spots.min()
        max_spots = spots.max()

        nb_colors = int((max_spots-min_spots+1)*1)
        my_cmap = cm.get_cmap(self.mpl_colormap,nb_colors)

        y_positions = self.helical_visual_positions
        y_start = self.helical_visual_start
        y_end = self.helical_visual_end
        y_height = self.helical_visual_height

        log.debug("visual positions for helical scan: %s" % str(y_positions))
        log.debug("            visual helical_height: %s", self.helical_visual_height)
        log.debug("                          y_start: %s", y_start)
        log.debug("                            y_end: %s", y_end)
        log.debug("         visual helical_height(2): %s", str(y_start - y_end))

        top = self.snapshot_info[helicalno+1]['top']
        bottom = self.snapshot_info[helicalno+1]['bottom']

        if self.only_helical:
            x_0 = (self.right + self.left)/2.0
        else:
            x_0 = self.x_best
        xticks = [self.left,x_0, self.right]
        #yticks = [self.top,y_start, y_end, self.bottom]
        yticks = [top, y_start, y_end, bottom]
        log.debug("helical is %s, yticks are: %s" % (helicalno, str(yticks)))

        xlabels = [ "%.3f" % label for label in xticks]
        ylabels = [ "%.3f" % label for label in yticks]

        axsnap.set_xticks(xticks)
        axsnap.set_yticks(yticks)
        axsnap.set_xticklabels(xlabels,fontsize=8, rotation=30)
        axsnap.set_yticklabels(ylabels,fontsize=8)

        self.show_grid(axsnap, helical=True)
        self.show_grid(axheat, helical=True)

        w = self.mesh_x_step
        h = self.helical_y_step

        self.show_snapshot(axheat,helicalno+1)
        axheat.axis([self.x_best-w/2.0-2*w, self.x_best+w/2.0+2*w, y_end, y_start])
        xticks = [self.x_best,]
        xlabels = ["%.3f" % self.x_best, ]
        ylabels = [ "%.3f" % label for label in y_positions]
        axheat.set_xticks(xticks)
        axheat.set_xticklabels(xlabels, fontsize=8)
        axheat.set_yticks(y_positions)
        axheat.set_yticklabels(ylabels, fontsize=8)


        for i in range(self.helical_nimgs):
            xc = self.x_best
            yc = y_positions[i] - self.helical_y_halfstep
            val = int(spots[i])
            xy = xc-w/2.0,yc
            spot_no = 1.0 - (val - min_spots) / float(nb_colors)
            color = my_cmap(spot_no)
            p = Rectangle(xy,color=color,alpha=0.2,width=w, height=h)
            p2 = Rectangle(xy,color=color,alpha=0.2,width=w, height=h)
            axheat.add_patch(p)
            axsnap.add_patch(p2)
            axheat.text(xc-w/3.0,yc+h/2.0,str(val), fontsize=7)

    def snapshots_to_report(self):

        snap_titles = ["MESH", "Helical@ omega+120", "Helical@ omega+240"]

        for snap_no in range(len(self.ax_snap)):
            title = snap_titles[snap_no]
            ax = self.ax_snap[snap_no]
            ax.set_title(title)
            self.show_snapshot(ax, snap_no)

    def show_snapshot(self, ax, snap_no):
        snapshot_filename = self.snapshot_files[snap_no]
        if snapshot_filename is None:
            return  # no scan, see collect_snapshots
        image = plt.imread(snapshot_filename)
        total_range = self.snapshot_info[snap_no]['range']
        log.debug(" - showing snapshot %d - total_range is %s" % (snap_no, str(total_range)))
        ax.imshow(image, extent=total_range, aspect='auto')

    def show_grid(self, mpl_axis, helical=False):
        if helical:
            x = self.x_best - self.mesh_x_halfstep
            y_start = self.helical_visual_start
            y_end = self.helical_visual_end
            y = y_start < y_end and y_start or y_end
            w = self.mesh_x_step
            h = abs(self.helical_visual_height)
        else:
            x = self.mesh_x_start < self.mesh_x_end and self.mesh_x_start or self.mesh_x_end
            y = self.mesh_y_start < self.mesh_y_end and self.mesh_y_start or self.mesh_y_end
            w = abs(self.mesh_width)
            h = abs(self.mesh_height)

        xy = [x,y]

        rect = Rectangle(xy, width=w, height=h, fill=False, alpha=0.4, color='red')
        mpl_axis.add_patch(rect)

    def show_spots(self, ax, spots, show_values=False):

        w=abs(self.mesh_x_step)
        h=abs(self.mesh_y_step)

        # create a colormap to be used
        min_spots = spots.min()
        max_spots = spots.max()

        nb_colors = int((max_spots-min_spots+1)*1)
        my_cmap = cm.get_cmap(self.mpl_colormap,nb_colors)

        # draw color rectangles for each spot

        for i in range(self.mesh_nb_lines):
            for j in range(self.mesh_img_per_line):
                coord = (i,j)
                xc = self.x_grid[coord] - abs(self.mesh_x_halfstep)
                yc = self.y_grid[coord] - abs(self.mesh_y_halfstep)

                val = int(spots[coord])
                xy = xc,yc
                spot_no = 1.0 - (val - min_spots) / float(nb_colors)
                color = my_cmap(spot_no)
                p = Rectangle(xy,color=color,alpha=0.2,width=w, height=h)
                ax.add_patch(p)
                if show_values:
                   tx = xc - self.mesh_x_step - w/3.0
                   ty = yc + self.mesh_y_halfstep
                   ax.text(tx,ty,str(val), fontsize=7)

        # hightlight maximum value with an empty red rectangle
        index_max = np.unravel_index(spots.argmax(),spots.shape)

        val = spots[index_max]
        x = self.x_grid[index_max] - abs(self.mesh_x_halfstep)
        y = self.y_grid[index_max] - abs(self.mesh_y_halfstep)

        if val > self.minspots:
           w=abs(self.mesh_x_step)
           h=abs(self.mesh_y_step)
           p = Rectangle((x,y),color='red',fill=False,width=w, height=h)
           ax.add_patch(p)

    def show_center(self, ax):
        if self.x_best is None or self.y_best is None:
            return
        c = Circle((self.x_best, self.y_best), self.mesh_x_halfstep / 5.0, fill = True, color="green")
        ax.add_patch(c)

    def log_msg(self, msg, subsystem=None):
        if not self.log_file:
            return

        dtime = datetime.now()
        with open(self.log_file,'a') as fd:
            fd.write("%s - %s\n" % (str(dtime), msg))

    ##  dials end
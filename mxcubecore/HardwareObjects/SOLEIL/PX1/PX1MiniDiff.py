
import logging
from typing import NamedTuple

import gevent
import gevent.event
import time
import os
import cv2
import numpy as np
from redis_camera import camera
from imageio import imwrite
try:
    # The gevent flavour: a murko request then lets the hub run, so omega can
    # turn to the next centring angle while murko works on the last image.
    import zmq.green as zmq
except ImportError:
    import zmq
import pickle

from mxcubecore.HardwareObjects.GenericDiffractometer import (
    GenericDiffractometer,
)
#from mxcubecore.HardwareObjects import sample_centring

from mxcubecore import HardwareRepository as HWR
from mxcubecore.HardwareObjects import sample_centring
from mxcubecore.model.queue_model_objects import CentredPosition
from mxcubecore.HardwareObjects.SOLEIL.PX1.px1_wait import nearest, wait_until
from mxcubecore.HardwareObjects.SOLEIL.PX1 import loop_finder, sample_scan
import math
import socket as _socket

log = logging.getLogger("HWR")

class MurkoUnavailable(RuntimeError):
    """Murko cannot be reached: no automatic centring is possible.

    abort_queue tells the queue entry to stop the whole queue rather than
    skip the node - without murko the unattended collect cannot go on.
    """

    abort_queue = True


class DarkView(RuntimeError):
    """The camera sees no light: that tells nothing about the sample.

    Every sample of the queue would be unmounted for it: stop the queue.
    """

    abort_queue = True


def _norm_zoom(value):
    """'Zoom 2', 'zoom2', 'ZOOM_2' -> 'zoom2'."""
    return str(value).lower().replace(" ", "").replace("_", "")

"""
# Rewrote the function get_predictions to avoid needing the dependencies of murko/utils.py

import sys
murko_path = os.getenv("MURKO_PATH")
sys.path.insert(1, murko_path)
from utils import (
    get_predictions,
)
"""


class Turn(NamedTuple):
    """The frames of one turn of omega."""

    frames: np.ndarray  # grey, shrunk
    omegas: np.ndarray  # degrees
    pixels_per_mm: float  # of the shrunk frames
    at: dict  # {role: mm}, where the goniometer was
    half: np.ndarray  # grey, half the camera's size: for the 3D model


class PX1MiniDiff(GenericDiffractometer):
    def __init__(self, name):
        super().__init__(name)

        # Set while no centring runs. Cleared by emit_centring_started, set
        # again by emit_centring_successful / emit_centring_failed - the very
        # end of a centring, after centring_done has moved the motors. The
        # unattended pipeline waits on it instead of sleeping a fixed time.
        self._centring_idle = gevent.event.Event()
        self._centring_idle.set()
        # Why the last centring failed, if it raised (see centring_done).
        self.last_centring_error = None
        # The crystal murko saw in the last image it analysed, as a 0/1 mask
        # in the pixels of that image; None when it saw none or this murko
        # sends no mask. The grid task colours its cells from it.
        self.crystal_mask = None

        #Attribute that holsd the "ON" "OFF" state for the light UI button
        #The button has in fact nothing to do with the light direcly
        #it should just chande the psase to VISU_SAMPLE when pressed and to DEFAULT

    default_arrow_step = 0.1   # 100 microns default for arrow movements. otherwise configure in zoom.xml with arrowStep

    grid_direction = {"fast": (1, 0),
                      "slow": (0, 1),
                      "omega_ref" : 0}

    def init(self):
        self.zoom = self.get_object_by_role("zoom")
        self.smargon = self.get_object_by_role("smargon")
        self.smargon_state = None
        self.connect(self.smargon, "stateChanged", self.smargon_state_changed)
        self.chip_mode = False
        self.light_arm = self.get_object_by_role('lightarm')
        self.px1conf_ho = self.get_object_by_role('px1configuration')
        self.px1env_ho = self.get_object_by_role('px1environment')
        self.connect(self.px1env_ho, "phaseChanged", self._env_phase_changed)
        try:
            self._env_phase_changed(self.px1env_ho.get_current_phase())
        except Exception:
            logging.getLogger("HWR").exception("PX1MiniDiff: cannot read the phase")
        self.pixels_per_mm_x = 0
        self.beam_x = None
        self.beam_y = None
        self.pixels_per_mm_y = 0
        self.arrow_step = self.default_arrow_step
        self.backlight = self.get_object_by_role("backlight")
        # What centres the sample in an automatic centring: "classical"
        # (loop_finder.py and sample_scan.py) or "murko"
        self.finder = self.get_property("centring_finder", "classical")
        self.scan = None  # the last (Scan, Turn), see _scan
        self.reconstruction = self.get_object_by_role("reconstruction")
        self.update_zoom_calibration()

        GenericDiffractometer.init(self)

        self.phase_list = [
                GenericDiffractometer.PHASE_TRANSFER,
                GenericDiffractometer.PHASE_CENTRING,
                GenericDiffractometer.PHASE_COLLECTION,
                GenericDiffractometer.PHASE_DEFAULT,
                "VISU_SAMPLE",
                GenericDiffractometer.PHASE_UNKNOWN,
                GenericDiffractometer.PHASE_PARTY,]

        self.centring_methods = {
             GenericDiffractometer.CENTRING_METHOD_MANUAL: \
                 self.px1_manual_centring,
             GenericDiffractometer.CENTRING_METHOD_AUTO: \
                 self.px1_automatic_centring,
             GenericDiffractometer.CENTRING_METHOD_MOVE_TO_BEAM: \
                 self.start_move_to_beam}

    def _murko_address(self):
        try:
            return os.environ["MURKO_HOST"], int(os.environ["MURKO_PORT"])
        except (KeyError, ValueError):
            raise MurkoUnavailable("MURKO_HOST / MURKO_PORT are not set")

    def is_murko_available(self, timeout=2):
        """True when murko's port accepts a connection, or murko is not used."""
        if self.finder != "murko":
            return True
        try:
            host, port = self._murko_address()
            _socket.create_connection((host, port), timeout).close()
            return True
        except (OSError, MurkoUnavailable) as ex:
            log.error("PX1MiniDiff: murko is not reachable: %s", ex)
            return False

    def px1_start(
        self,
        centring_motors_dict,
        pixelsPerMm_Hor,
        pixelsPerMm_Ver,
        beam_x,
        beam_y,
        chi_angle=0,
        n_points=2,
        phi_incr=120.0,
        sample_type="LOOP",
        automatic=False,
    ):

        global CURRENT_CENTRING

        phi, phiy, phiz, sampx, sampy = sample_centring.prepare(centring_motors_dict)

        CURRENT_CENTRING = gevent.spawn(
            self.px1_center,
            phi,
            phiy,
            phiz,
            sampx,
            sampy,
            pixelsPerMm_Hor,
            pixelsPerMm_Ver,
            beam_x,
            beam_y,
            chi_angle,
            n_points,
            phi_incr,
            sample_type,
            automatic=automatic,
        )
        return CURRENT_CENTRING

    pictures = "/home/experiences/proxima1/com-proxima1/arthur_mxcube/MurkoImagingTest"

    def takePictureAnalysis(self, folder='MurkoImagingTest', path=None):
        """
        would be great to integrate InFine the different lighting conditions with the ringlight
        """
        pathing = os.path.join(os.path.dirname(self.pictures), folder)
        os.makedirs(pathing, exist_ok=True)
        timestamp = time.strftime("%Y%m%d-%H%M%S")
        img = None
        imgName = pathing + "/img_" + timestamp + ".jpg"
        try:
            redisCamera = camera()
            img = redisCamera.get_image()
            if path != None:
                imgName = path
                os.makedirs(os.path.dirname(path), exist_ok=True)
            imwrite(imgName, img)
            if path != None:
                og_image = cv2.imread(imgName)
                height, width = og_image.shape[:2]
                center_x, center_y = width // 2, height // 2
                size = 25
                color = (0, 0, 255)
                thickness = 2
                cv2.line(og_image, (center_x - size, center_y), (center_x + size, center_y), color, thickness)
                cv2.line(og_image, (center_x, center_y - size), (center_x, center_y + size), color, thickness)
                cv2.imwrite(imgName, og_image)
            log.debug("img saved as %s" %imgName)
        except Exception as e:
            logging.getLogger("user_level_log").info("%s" %e)
        return img, imgName

    murko_timeout = 30  # s, one prediction; murko answers in about a second

    def __get_predictions__(self, request_arguments, host="localhost", port=89019, verbose=False):
        start = time.time()
        context = zmq.Context()
        socket = context.socket(zmq.REQ)
        socket.setsockopt(zmq.LINGER, 0)
        try:
            socket.connect("tcp://%s:%d" % (host, port))
            socket.send(pickle.dumps(request_arguments))
            # A murko that is down would otherwise hang the centring, and the
            # whole queue behind it, for ever.
            if not socket.poll(self.murko_timeout * 1000):
                raise MurkoUnavailable(
                    "murko (%s:%s) did not answer in %s s" % (host, port, self.murko_timeout)
                )
            predictions = pickle.loads(socket.recv())
        finally:
            socket.close()
            context.term()
        log.debug("murko answered in %.2f s", time.time() - start)
        return predictions

    def estimate_click_murko(self, frame, forceSquaredGrid=False, imgName=None, useInsideLoop=False):
        """Gets relative coordinates from murko

        Calls the murko server running on localhost:89011 to retrieve estimated
        relative coordinates of the crystal presence in the image given

        Args:
            frame: current frame to be analysed

        Returns:
            Relative coordinates (x, y) of the click a user would do.
            If there is a crystal this would be the center of the crystal
            If not it would be the center of the loop seen in the frame
            If nothing is found would be (0.5, 0.5) being center of the frame
        """

        if (frame is None):
            frame = '/home/experiences/proxima1/com-proxima1/arthur_mxcube/img_test.jpg'
            frame = HWR.beamline.sample_view.camera.get_last_image()
            HWR.beamline.sample_view.save_snapshot("/home/experiences/proxima1/com-proxima1/arthur_mxcube/image_testing.jpg")

        """
        TODO
        Add warning in case murko isn't up
        """

        request_args = {}
        request_args["to_predict"] = frame
        request_args["description"] = [
            "foreground",
            "crystal",
            "loop_inside",
            "loop",
            ["crystal", "loop"],
            ["crystal", "loop", "stem"],
        ]
        request_args["save"] = False
        request_args["prefix"] = "predicted"
        mhost, mport = self._murko_address()
        analysis = self.__get_predictions__(request_args, host=mhost, port = mport)
        descriptions = analysis['descriptions'][0]

        crystal = descriptions.get("crystal")
        self.crystal_mask = None
        if isinstance(crystal, dict) and crystal.get("present") and crystal.get("notion_mask") is not None:
            # notion_mask is at murko's prediction size: scale it to the image
            self.crystal_mask = cv2.resize(
                np.asarray(crystal["notion_mask"], dtype=np.uint8),
                (int(os.getenv("MURKO_SIZEX")), int(os.getenv("MURKO_SIZEY"))),
                interpolation=cv2.INTER_NEAREST,
            )

        analysis_good = descriptions['present']
        y_center_aoi, x_center_aoi = -1, -1

        if analysis_good == 1:
            loop_present, y_center_aoi, x_center_aoi, height_aoi, width_aoi = descriptions["aoi_bbox"]
            if loop_present:
                log.debug(
                    "Loop found! Its bounding box parameters in fractional coordianates are: center (vertical %.3f, horizontal %.3f), height %.3f, width %.3f"
                    % (y_center_aoi, x_center_aoi, height_aoi, width_aoi)
                )
            else:
                log.debug("loop not found")

            y_center_click, x_center_click = descriptions["most_likely_click"]
            log.debug("Most likely click to be at [%.3f, %.3f]" % (y_center_click, x_center_click))

            if imgName and loop_present:
                # Preparing variables and image to save
                original_image = cv2.imread(imgName)
                original_height, original_width, _ = original_image.shape
                image_drawing_predictions = original_image.copy()
                sizePrediction = 320
                P = 1 # percentage augmentation or reduction of the predicted grid

                # Computations for inside loop prediction
                if useInsideLoop:
                    prediction_factor_height, prediction_factor_width = original_height / sizePrediction, original_width / sizePrediction
                    loop_inside = descriptions["loop_inside"]
                    y_center_loop, x_center_loop = loop_inside['r'] * prediction_factor_height, loop_inside['c'] * prediction_factor_width
                    height_loop, width_loop = loop_inside['h'] * prediction_factor_height, loop_inside['w'] * prediction_factor_width
                    loop_inside_not_found =  math.isnan(y_center_loop) or math.isnan(x_center_loop) or math.isnan(height_loop) or math.isnan(width_loop)
                    if not loop_inside_not_found:
                        y1_in, x1_in = int((y_center_loop - (height_loop / 2) * P)), int((x_center_loop - (width_loop / 2) * P))
                        y2_in, x2_in = int((y_center_loop + (height_loop / 2) * P)), int((x_center_loop + (width_loop / 2) * P))

                position_click = (int(x_center_click * original_width), int(y_center_click * original_height))
                cv2.circle(image_drawing_predictions, position_click, 5, (0, 255, 255), -1) # Yellow most_likely_click

                y1, x1 = int((y_center_aoi - (height_aoi / 2) * P) * original_height), int((x_center_aoi - (width_aoi / 2) * P) * original_width)
                y2, x2 = int((y_center_aoi + (height_aoi / 2) * P) * original_height), int((x_center_aoi + (width_aoi / 2) * P) * original_width)

                position_center_aoi = (int(x_center_aoi * original_width), int(y_center_aoi * original_height))
                cv2.rectangle(image_drawing_predictions, (x1, y1), (x2, y2), (255, 0, 0), 2) # Blue bbox
                if useInsideLoop and not loop_inside_not_found:
                    cv2.rectangle(image_drawing_predictions, (x1_in, y1_in), (x2_in, y2_in), (255, 0, 255), 2) # Blue bbox
                cv2.circle(image_drawing_predictions, position_center_aoi, 5, (0, 0, 255), -1) # Red center of bbox
                cv2.circle(image_drawing_predictions, (x1, y2), 5, (0, 255, 0), -1) # Green BottomLeft angle

                if "frozen" in descriptions:
                    frozen_prob = descriptions["frozen"]["probability"]
                    frozen_flag = descriptions["frozen"]["present"]
                    frozen_text = "Frozen: %.1f%% (%s)" % (
                        frozen_prob * 100.0,
                        "FROZEN" if frozen_flag else "not frozen",
                    )
                    text_color = (0, 0, 255) if frozen_flag else (0, 200, 0)  # BGR
                else:
                    frozen_text = "Frozen: head not available in this model"
                    text_color = (150, 150, 150)

                font = cv2.FONT_HERSHEY_SIMPLEX
                font_scale = max(0.6, original_width / 1600.0)
                thickness = max(1, int(font_scale * 2))
                text_x = 10
                text_y = original_height - 10
                cv2.putText(image_drawing_predictions, frozen_text, (text_x, text_y),
                            font, font_scale, (0, 0, 0), thickness + 2, cv2.LINE_AA)
                cv2.putText(image_drawing_predictions, frozen_text, (text_x, text_y),
                            font, font_scale, text_color, thickness, cv2.LINE_AA)


                tmpName = imgName[:-4] + "_analysis.jpg"
                cv2.imwrite(tmpName, image_drawing_predictions)

        else:
            logging.getLogger("user_level_log").debug("nothing found on image, click on center")
            return 0, 0, 0.5, 0.5  # no size: no grid

        log.debug("Murko finished computing position for image")

        if forceSquaredGrid:
            return width_aoi, height_aoi, y_center_aoi, x_center_aoi
        elif useInsideLoop and not loop_inside_not_found:
            return width_loop, height_loop, y_center_click, x_center_click
        else:
            return width_aoi, height_aoi, y_center_click, x_center_click

    def px1_center_murko(self, X, Y, phi_positions, phi, n_points, PHI_ANGLE_START, phi_incr):
        """ Method to center the sample using the Neural Network murko

        WIP
        Take last frame, send to murko to get coordinates and add to positions list.
        This could be improved with multithreading instead of waiting for murko results
        to start moving the motors for the next position.

        Args:
            X: list of X coords where a click event happened, should be given
                to this method empty
            Y: list of Y coords where a click event happened, should be given
                to this method empty
            PHI: list of coords phi of the sample when a click event happened,
                should be given to this method empty
            phi: variable to control the movement in phi of the sample
            n_points: number of points to be taken by the user
            PHI_ANGLE_START: unused, kept for the call signature
        Returns:
            No return value, coordinates stored in X, Y, PHI

        """
        # One rotation per image: n clicks, n rotations, so the centring ends
        # at start + n * phi_incr - the start orientation for 3 x 120. The
        # grid is drawn at the angle the centring ends at, so it must end
        # where it started. Each rotation starts as soon as its image is
        # taken and murko works on that image while omega turns.
        original_width, original_height = int(os.getenv("MURKO_SIZEX")), int(os.getenv("MURKO_SIZEY"))
        for i in range(n_points):
            phi.wait_ready()
            if i:
                self.wait_fresh_frame()
            angle = phi.get_position()
            img, imgName = self.takePictureAnalysis()
            phi.sync_move(angle + phi_incr, wait=False)

            _, _, y_click, x_click = self.estimate_click_murko(img, imgName=imgName)
            x_coord = x_click * original_width
            y_coord = y_click * original_height
            log.debug("Center found at [%s;%s] (omega %.2f)", x_coord, y_coord, angle)
            X.append(x_coord)
            Y.append(y_coord)
            phi_positions.append(angle)

    def estimate_click(self, frame, imgName=None, useInsideLoop=False):
        """(width, height, y, x) of the loop on frame, in fractions, from the
        configured finder. The classical one gives no crystal mask, and a
        zero size when it sees no loop."""
        if self.finder == "murko":
            return self.estimate_click_murko(frame, imgName=imgName, useInsideLoop=useInsideLoop)
        self.crystal_mask = None
        if self.scan and self.scan[0].box and self._is_placed():
            return self._scan_grid(frame, imgName)
        finding = loop_finder.find([frame], self.pixels_per_mm_x)[0]
        if imgName:
            cv2.imwrite(imgName[:-4] + "_classical.jpg", loop_finder.draw(frame, finding))
        if finding.box is None:  # no loop: no grid
            height, width = frame.shape[:2]
            return 0, 0, self.beam_y / height, self.beam_x / width
        x1, y1, x2, y2 = finding.box
        return x2 - x1, y2 - y1, finding.click[1], finding.click[0]

    # ------------------------------------------------------------------
    # The classical centring. What it looks for is one goniometer position,
    # the one with the sample on the beam (sample_scan.centred): the tip's
    # from a quarter turn (position), the loop's from a turn at zoom 1, the
    # crystals' from a turn at zoom 2, each starting from the one before.
    # ------------------------------------------------------------------

    scan_shrink = 4  # the frames analysed are the camera's shrunk this many times
    last_way = 1  # the way omega turned last: scans alternate, the first is -
    placed = None  # where position() or a scan put the sample, {role: mm}
    empty = None  # (pixels_per_mm, the view without the pin), see _watch
    reconstruction = None  # the 3D model (PX1Reconstruction), when configured

    def _at(self):
        return {role: self.motor_hwobj_dict[role].get_position() for role in ("phiy", "sampx", "sampy")}

    def _is_placed(self):
        """The goniometer is where the positioning or the last scan left it."""
        at = self._at()
        return bool(self.placed) and all(abs(at[role] - self.placed[role]) < 0.01 for role in at)

    def _place(self, target, omega=None):
        """Move to target, {role: mm}, and to omega, as one command. Raises
        when an axis cannot go there or stops short of it."""
        start, targets = self._at(), {}
        for role, value in target.items():
            motor = self.motor_hwobj_dict[role]
            low, high = motor.get_limits() or (0, 0)
            if low < high and not low <= value <= high:
                raise RuntimeError("%s would go to %.3f, its limits are %.3f and %.3f" % (role, value, low, high))
            targets[motor.motor_name] = value
        if omega is not None:
            targets["omega"] = nearest(omega, self.smargon.get_position("omega"))
        self.smargon.move_motors(targets, wait=True)
        self.wait_fresh_frame()
        end = self._at()
        log.info("[UC] moved by %s mm", {role: round(end[role] - start[role], 3) for role in target})
        for role, value in target.items():
            if abs(end[role] - value) > 0.02:
                raise RuntimeError("%s stopped at %.3f instead of %.3f" % (role, end[role], value))

    def turn_face_on(self):
        """Turn the loop of the last scan face on, as its box is, when the
        sample is still where the scan put it: a scan at zoom 1 leaves omega
        where the turn ended."""
        if self.scan and self.scan[0].box and self._is_placed():
            omega = nearest(self.scan[0].omega, self.get_omega_position())
            if abs(omega - self.get_omega_position()) > 1:
                self._place({}, omega)

    def _centred(self, sightings):
        """The goniometer position with the point seen at sightings, [(x, y,
        omega)] in camera pixels at this position, on the beam."""
        return sample_scan.centred(sightings, self._at(), (self.beam_x, self.beam_y), self.pixels_per_mm_x)

    def _shrunk(self, frame, shrink=None):
        """A frame grey, and shrunk scan_shrink times."""
        grey = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_RGB2GRAY)
        scale = 1 / (shrink or self.scan_shrink)
        return cv2.resize(grey, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)

    def _to_camera(self, pixel):
        """A pixel of a shrunk frame, in camera pixels."""
        return pixel * self.scan_shrink + (self.scan_shrink - 1) / 2

    def _far_end(self, grey):
        """The loop_finder.End of the pin on a shrunk frame, in camera pixels."""
        ppm = self.pixels_per_mm_x
        empty = self.empty[1] if self.empty and self.empty[0] == ppm else None
        end = loop_finder.far_end(grey, ppm / self.scan_shrink, empty)
        return end and end._replace(x=self._to_camera(end.x), y=self._to_camera(end.y))

    def _look(self, apart=0.3, timeout=10, tolerance=0.01):
        """The far end of the pin once it is the same on two frames taken
        apart seconds apart: the sample does not move any more. None when
        there is no pin in view. A dark view is not an empty one: its light is
        set again, and DarkView raised when it stays dark."""
        deadline, last, lit = time.time() + timeout, False, False
        while True:
            grey = self._shrunk(self.takePictureAnalysis()[0])
            if loop_finder.unlit(grey):
                if lit:
                    raise DarkView("the camera view is dark, check the light")
                log.warning("[UC] the view is dark: setting the light again")
                self.light_arm._adjust_light_level()
                self.wait_fresh_frame(frames=3)
                lit = True
                continue
            end = self._far_end(grey)
            near = tolerance * self.scan_shrink * grey.shape[1]
            still = end is None and last is None or (
                end and last and max(abs(end.x - last.x), abs(end.y - last.y)) < near)
            if still or time.time() > deadline:
                log.info("[UC] %s%s", "the pin ends at %s" % (end,) if end else "no pin in view",
                         "" if still else ", still moving after %d s" % timeout)
                return end
            last = end
            gevent.sleep(apart)
            self.wait_fresh_frame()

    def _watch(self, turn):
        """[(End, omega)] of the pin on some 30 frames of a turn. What moves
        is the pin: the turn gives the view without it (empty), kept for the
        looks that follow."""
        empty, ppm = loop_finder.empty_view(turn.frames), self.pixels_per_mm_x
        if self.empty and self.empty[0] == ppm:
            empty = np.maximum(empty, self.empty[1])
        self.empty = (ppm, empty)
        step = max(1, len(turn.frames) // 30)
        ends = [(self._far_end(grey), omega) for grey, omega in zip(turn.frames[::step], turn.omegas[::step])]
        return [(end, omega) for end, omega in ends if end]

    def _search(self, cycles=3):
        """Bring a pin that is out of view into it, or raise.

        Turns omega by 4 x 90°, watching all along: a pin as long as the view
        crosses the axis, in the middle of the view, twice a turn. When
        nothing shows the pin is too short: it is moved in by half a view, and
        omega turned the other way.
        """
        user_log, phi = logging.getLogger("user_level_log"), self.motor_hwobj_dict["phi"]
        user_log.warning("Nothing in view: turning omega to find the sample")
        for cycle in range(cycles):
            if cycle:
                user_log.warning("Still nothing in view: moving the pin in")
                self._place(self._centred([(0, self.beam_y, phi.get_position())]))
                if self._look():
                    return
            way = -self.last_way
            for _ in range(4):
                turn = self._turn(way * 90)
                seen = self._watch(turn)
                if len(seen) < min(3, len(turn.frames) / 10):  # a glare, at most
                    continue
                end, omega = min(seen, key=lambda sighting: abs(sighting[0].y - self.beam_y))
                log.info("[UC] search: seen on %d frames, best at omega %.0f: %s", len(seen), omega, end)
                phi.sync_move(omega)
                self.wait_fresh_frame()
                if self._look():
                    return
        raise RuntimeError("no sample in view")

    def _follow(self, moves=7, tolerance=0.05):
        """Bring the tip to the beam at this omega, by translations. Where the
        pin leaves the view, that point goes to the beam: half a view at most
        each time, until the tip shows. Returns where it is: (x, y, omega)."""
        for _ in range(moves):
            end = self._look()
            if end is None:
                raise RuntimeError("the pin went out of view")
            seen = (end.x, end.y, self.get_omega_position())
            if not end.cut and self._off_beam(end) < tolerance:
                return seen
            self._place(self._centred([seen]))
        raise RuntimeError("the tip is not on the beam after %d moves" % moves)

    def _off_beam(self, end):
        """mm from the beam, in the view."""
        return math.hypot(end.x - self.beam_x, end.y - self.beam_y) / self.pixels_per_mm_x

    def position(self, tolerance=0.1):
        """Put the pin's tip on the beam and on the omega axis: it then stays
        in view, and in focus, at every omega.

        Finds the pin (_search, at zoom 1 only), brings its tip to the beam
        (_follow), and turns omega by 90° to see how deep it is. Raises when
        that fails: the unattended collect goes on to unmount the sample.
        """
        user_log = logging.getLogger("user_level_log")
        self.placed = self.scan = self.empty = None
        self.update_zoom_calibration()  # read only when the zoom moves
        try:
            with self.smargon.procedure("positioning"):
                for _ in range(3):
                    if self._look() is None:
                        if not self._zoom_at(self._zoom_member("zoom1")):
                            raise RuntimeError("no sample in view")
                        self._search()
                    tips = [self._follow()]
                    seen = self._watch(self._turn(-self.last_way * 90))
                    # The tip standing still at both ends of the turn gives its
                    # depth; out of view at the end, the frames on the way do
                    end = self._look()
                    if end and not end.cut:
                        tips.append((end.x, end.y, self.get_omega_position()))
                    else:
                        tips += [(end.x, end.y, omega) for end, omega in seen if not end.cut]
                    self._place(self._centred(tips))
                    end = self._look()
                    if end and not end.cut and self._off_beam(end) < tolerance:
                        self.placed = self._at()
                        if self.reconstruction:
                            self.reconstruction.start()
                        user_log.info("Positioning: the tip of the pin is on the beam")
                        return
                raise RuntimeError("the tip does not stay on the beam when omega turns")
        except Exception as error:
            user_log.error("Positioning failed: %s" % error)
            raise

    def px1_center_scan(self):
        """Centre the sample from one turn of omega (sample_scan.py).

        At zoom 1 the target is the loop, or the pin's tip; at the others the
        crystals, or else the loop, looked for where zoom 1 found it. The
        sample is positioned first unless it was already (position).

        When the turn fails at zoom 1, the sample is positioned again and
        omega turned once more, the other way. At the others, the loop found
        at zoom 1 is taken as it is; without one the centring fails.
        """
        user_log = logging.getLogger("user_level_log")
        crystals = not self._zoom_at(self._zoom_member("zoom1"))
        self.update_zoom_calibration()  # read only when the zoom moves
        if not self._is_placed():
            self.position()
        known = self.scan if crystals else None  # of the same sample: placed
        if known and (known[0].kind != "loop" or known[0].box is None):
            known = None
        try:
            scan = self._scan(crystals, known)
        except Exception as error:
            log.exception("The 360° scan failed")
            user_log.warning("Scan failed (%s): %s" % (
                error, "positioning again" if not crystals else
                "taking the loop seen at zoom 1" if known else "no loop from zoom 1 either"))
            if not crystals:
                self.position()
                scan = self._scan(crystals)
            elif known:
                scan = known[0]
                self._place(self.placed, scan.omega)
                end = self._look()
                # Its tip as far from the beam as at zoom 1
                if end is None or abs((end.x - self.beam_x) / self.pixels_per_mm_x - scan.box[2]) > 0.1:
                    raise RuntimeError("the loop is not on the beam any more") from error
                self.scan = known
            else:
                raise
        self.placed = self._at()
        user_log.info("Scan: centred on the %s" % scan.kind)

    def _turn(self, degrees, velocity=None):
        """Turn omega by degrees, keeping every camera frame: a Turn.

        Each frame's omega comes from a straight line fitted to the omega
        read around each frame against time: the reading lags and may come
        from a cache. At velocity, degrees/s, or as fast as the goniometer is.
        """
        timeout = 30 + abs(degrees) / (velocity or 360)
        cam, phi = camera(), self.motor_hwobj_dict["phi"]
        self.wait_device_ready()
        start, way, full, at = phi.get_position(), np.sign(degrees), abs(degrees), self._at()
        frames, times, turned = [], [], []  # turned: degrees since the start
        self.last_way = way
        phi.sync_move(start + degrees, wait=False)
        last, deadline, still = cam.get_image_id(), time.time() + timeout, time.time()
        try:
            # Until omega is there, or has stopped just short of it (a
            # reading unchanged for 0.3 s within 5° of the end)
            while not turned or turned[-1] < full - 0.5:
                if time.time() > deadline:
                    raise RuntimeError("omega did not turn in %d s" % timeout)
                if turned and turned[-1] > full - 5 and time.time() - still > 0.3:
                    break
                if cam.get_image_id() == last:
                    gevent.sleep(0.002)
                    continue
                last, before = cam.get_image_id(), phi.get_position()
                frames.append(self._shrunk(cam.get_rgbimage(), shrink=2))
                times.append(time.time())
                turned.append(way * ((before + phi.get_position()) / 2 - start))
                if len(turned) < 2 or abs(turned[-1] - turned[-2]) > 0.01:
                    still = times[-1]
        finally:
            phi.wait_ready()  # nothing else before omega has stopped
        times, turned = np.array(times), np.array(turned)
        turning = (turned > 15) & (turned < full - 15)  # off the ramps
        if turning.sum() >= max(3, full / 36):
            turned = np.polyval(np.polyfit(times[turning], turned[turning], 1), times)
        elif full >= 360:
            raise RuntimeError("omega did not turn: %d frames while turning" % turning.sum())
        else:  # a slow camera: the omega read is good enough for a quarter turn
            log.warning("[UC] turn: only %d frames while turning", turning.sum())
        turned = turned.clip(0, full)
        # One frame per degree: the frames before omega starts and after it
        # stops would weigh their angle many times over
        keep = np.unique(np.round(turned), return_index=True)[1]
        half = np.array([frames[k] for k in keep])
        small = np.array([self._shrunk(frame, self.scan_shrink / 2) for frame in half])
        turn = Turn(small, start + way * turned[keep], self.pixels_per_mm_x / self.scan_shrink, at, half)
        log.info("[UC] turn: %d frames from %.0f° to %.0f° in %.1f s",
                 len(keep), turn.omegas[0], turn.omegas[-1], times[-1] - times[0])
        return turn

    def _scan(self, crystals, known=None):
        """Turn omega once, the other way than the last time, find the sample
        on the frames and put it on the beam; the loop face on at the end of a
        scan for crystals. Returns the Scan, kept with its turn for what
        follows: the next zoom, the grid (estimate_click) and the report
        (scan_picture).
        """
        turn = self._turn(-self.last_way * 360)
        self._to_model(turn)
        turn = turn._replace(half=None)  # not kept twice
        ppm = turn.pixels_per_mm
        loop = known and (self.beam_x / self.scan_shrink, -known[0].box[0] * ppm)  # it is on the beam
        scan = sample_scan.analyse(turn.frames, turn.omegas, ppm, crystals=crystals, known=loop)
        x, u, v = scan.target
        log.info("[UC] scan: %s, axis %.1f px from the beam's row", scan.kind, self._to_camera(scan.axis) - self.beam_y)
        target = {
            "phiy": turn.at["phiy"] - (self._to_camera(x) - self.beam_x) / self.pixels_per_mm_x,
            "sampx": turn.at["sampx"] - v / ppm,
            "sampy": turn.at["sampy"] + u / ppm,
        }
        if known:
            # The frames lag behind omega, the other way round at each turn:
            # half the difference is the lag, in degrees of a turn
            log.info("[UC] scan: loop face on at %.0f°, %.0f° at zoom 1", scan.omega % 180, known[0].omega % 180)
        self._place(target, scan.omega if crystals else None)
        self.scan = (scan, turn)
        return scan

    def _to_model(self, turn):
        """Give a turn to the 3D model, which is computed meanwhile. Returns
        a greenlet with what it tells, None without a model. Saves the turn as
        scan_<time>.npz in pictures, for review and to be replayed (see
        reconstruction.py)."""
        zoom = next((i for i in range(1, 11) if self._zoom_at(self._zoom_member("zoom%d" % i))), 0)
        ppm, beam = self.pixels_per_mm_x / 2, ((self.beam_x - 0.5) / 2, (self.beam_y - 0.5) / 2)
        # Compressing takes seconds: in a thread, the centring goes on
        gevent.get_hub().threadpool.spawn(
            np.savez_compressed, os.path.join(self.pictures, time.strftime("scan_%Y%m%d-%H%M%S.npz")),
            frames=turn.half, omegas=turn.omegas, pixels_per_mm=ppm, beam=beam, zoom=zoom, **turn.at)
        return self.reconstruction and self.reconstruction.add(turn.half, turn.omegas, ppm, beam, turn.at, zoom)

    def reconstruct(self, least=0.005, timeout=90):
        """Turn omega once more, slowly, for the 3D model at this zoom, then
        put the crystal it finds on the beam: on the omega axis, it turns on
        itself. Not for less than least, mm, nor than the model is unsure by.

        Raises when there is nothing to go by: the sample stays where the
        scans put it.
        """
        if self.reconstruction is None:
            raise RuntimeError("no reconstruction object configured")
        self.update_zoom_calibration()
        if not self.scan or not self._is_placed():
            raise RuntimeError("the sample is not where the scan put it")
        velocity = self.reconstruction.velocity
        with self.smargon.procedure("reconstruction"):
            usual = self.smargon.get_position("velocity")
            self.smargon.move("velocity", velocity, wait=True)
            try:
                turn = self._turn(-self.last_way * 360, velocity)
            finally:
                self.smargon.move("velocity", usual, wait=True)
            told = self._to_model(turn).get(timeout=timeout)
            if not told or not told["crystal"]:
                log.info("[3D] no crystal to centre on")
                return
            off = np.subtract(told["crystal"]["centre"], told["reference"])
            distance, error = float(np.linalg.norm(off)), told["crystal"]["error"]
            log.info("[3D] the crystal is %.1f um from the beam, known within %.1f um", 1000 * distance, 1000 * error)
            if distance <= max(least, 2 * error):
                return
            if distance > 0.1:  # the scan at zoom 2 centred it
                raise RuntimeError("the model has the crystal %.2f mm from where the scan put it" % distance)
            x, u, v = off
            try:
                self._place({"phiy": turn.at["phiy"] - x, "sampx": turn.at["sampx"] - v, "sampy": turn.at["sampy"] + u})
            except Exception:
                self._place(self.placed)  # where the grid is right
                raise
            self._moved_by(x, u, v)

    def _moved_by(self, x, u, v):
        """The last scan's target and box, around the new point on the beam."""
        scan, turn = self.scan
        target = np.add(scan.target, np.multiply((x, u, v), turn.pixels_per_mm))
        y = u * math.cos(math.radians(scan.omega)) - v * math.sin(math.radians(scan.omega))
        box = scan.box and tuple(np.subtract(scan.box, (x, y, x, y)))
        self.scan = (scan._replace(target=tuple(target), box=box), turn)
        self.placed = self._at()

    def scan_picture(self, omega):
        """The sample at omega, centred, as the last scan saw it (grey, the
        camera's size and zoom); None without such a scan, or when the sample
        was moved since."""
        if not self.scan or not self._is_placed():
            return None
        scan, turn = self.scan
        frame = turn.frames[np.abs((turn.omegas - omega + 180) % 360 - 180).argmin()]
        x, y = sample_scan.project(scan, omega)
        s, (height, width) = self.pixels_per_mm_x / turn.pixels_per_mm, frame.shape
        to_beam = np.float32([[s, 0, self.beam_x - s * x], [0, s, self.beam_y - s * y]])
        picture = cv2.warpAffine(frame, to_beam, (self.scan_shrink * width, self.scan_shrink * height),
                                 borderMode=cv2.BORDER_REPLICATE)
        return cv2.cvtColor(picture, cv2.COLOR_GRAY2BGR)

    def _scan_grid(self, frame, imgName):
        """(width, height, y, x) of the last scan's grid, in fractions of
        frame: the scan's target is on the beam. Around crystals, 2 more
        cells on each side."""
        scan = self.scan[0]
        (x1, y1, x2, y2), crystal = scan.box, scan.kind == "crystal"
        if crystal:
            cell_x, cell_y = HWR.beamline.beam.get_beam_size()
            x1, y1, x2, y2 = x1 - 2 * cell_x, y1 - 2 * cell_y, x2 + 2 * cell_x, y2 + 2 * cell_y
        height, width = frame.shape[:2]
        left, right = (self.beam_x + np.array([x1, x2]) * self.pixels_per_mm_x).astype(int)
        top, bottom = (self.beam_y + np.array([y1, y2]) * self.pixels_per_mm_y).astype(int)
        if imgName:
            drawing = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)
            cv2.rectangle(drawing, (left, top), (right, bottom), (0, 200, 0) if crystal else (255, 0, 0), 2)
            cv2.imwrite(imgName[:-4] + "_scan.jpg", drawing)
        return (right - left) / width, (bottom - top) / height, (top + bottom) / 2 / height, (left + right) / 2 / width

    def px1_center_user_input(self, X, Y, phi_positions, phi, n_points, PHI_ANGLE_START, phi_incr):
        """ Method to get the user inputs for the centring of the sample

        global USER_CLICKED_EVENT is assumed declared before calling this method

        Args:
            X: list of X coords where a click event happened, should be given
                to this method empty
            Y: list of Y coords where a click event happened, should be given
                to this method empty
            PHI: list of coords phi of the sample when a click event happened,
                should be given to this method empty
            phi: variable to control the movement in phi of the sample
            n_points: number of points to be taken by the user
            PHI_ANGLE_START: original position phi of the sample, used to
                return to original location after movements
        Returns:
            No return value, coordinates stored in X, Y, PHI

        """

        # OBTAIN CLICKS
        while True:
            # The clicks arrive through sample_centring.user_click
            sample_centring.USER_CLICKED_EVENT = gevent.event.AsyncResult()
            user_info = sample_centring.USER_CLICKED_EVENT.get()
            if user_info == "abort":
                raise gevent.GreenletExit()  # _px1_center restores the start
            x, y = user_info

            X.append(x) # X needed later
            Y.append(y) # Y needed later
            phi_positions.append(phi.get_position()) # PHI needed later

            if len(X) == n_points:
                # PHI_LAST_ANGLE = phi.get_position()
                # GO_ANGLE_START = PHI_ANGLE_START - PHI_LAST_ANGLE
                sample_centring.READY_FOR_NEXT_POINT.set()
                # phi.sync_move_relative(GO_ANGLE_START)
                break

            phi.sync_move_relative(phi_incr)
            sample_centring.READY_FOR_NEXT_POINT.set()

        logging.getLogger("user_level_log").info(
            "returning PHI to initial position %s" % PHI_ANGLE_START
        )
        phi.sync_move(PHI_ANGLE_START)

    def px1_center_computations(self, X, Y, beam_x, beam_y, phi_positions, PhiCamera, n_points):
        """ Method to compute the positions need to center the sample based on
            X and Y coordiantes

        Args:
            X: list of X coordinates to use for centring
            Y: list of Y coordinates to use for centring
            beam_x:
            beam_y:
            phi_positions: list of PHI positions to use for centring
            PhiCamera: phi value to add to correctly compute angle
            n_points: number of points taken as input
        Return:
            x_echantillon: resulting x coordinate to center sample to
            y_echantillon: resulting y coordinate to center sample to
            z_echantillon: resulting z coordinate to center sample to

        """

        P, Q, XB, YB, ANG = [], [], [], [], []

        log.debug("sample_centring: INPUT for calculation")
        log.debug(
            "sample_centring:   beam_x = %s, beam_y = %s " % (beam_x, beam_y)
        )
        log.debug(
            "sample_centring:   X = %s, Y = %s " % (str(X), str(Y))
        )
        log.debug(
            "sample_centring:   PHI = %s, PhiCamera = %s, n_points = %s "
            % (str(phi_positions), PhiCamera, n_points)
        )

        try:
            for i in range(n_points):
                xb = X[i] - beam_x
                yb = Y[i] - beam_y
                ang = math.radians(phi_positions[i] + PhiCamera)

                XB.append(xb)
                YB.append(yb)
                ANG.append(ang)

            for i in range(n_points):
                y0 = YB[i]
                a0 = ANG[i]
                if i < (n_points - 1):
                    y1 = YB[i + 1]
                    a1 = ANG[i + 1]
                else:
                    y1 = YB[0]
                    a1 = ANG[0]

                p = (y0 * math.sin(a1) - y1 * math.sin(a0)) / math.sin(a1 - a0)
                q = (y0 * math.cos(a1) - y1 * math.cos(a0)) / math.sin(a0 - a1)

                P.append(p)
                Q.append(q)

            x_echantillon = -sum(P) / n_points
            y_echantillon = sum(Q) / n_points
            z_echantillon = -sum(XB) / n_points
        except:
            import traceback

            log.info(
                "sample_centring: error while centring: %s"
                % traceback.format_exc()
            )

        return (x_echantillon, y_echantillon, z_echantillon)

    def px1_center_move_motors(self, echantillon, sample, pixelsPerMm_Hor, PHI_ANGLE_START, phi):
        """ Method to move motors given a certain set of coordinates

        Args:
            echantillon: (x_echantillon, y_echantillon, z_echantillon)
                positions computed for the sample
            sample: (sampx, sampy, phiy)
                hwo to get current position of sample
            pixelsPerMm_Hor: conversion rate from computed position on screen
                to real world movement
            PHI_ANGLE_START: phi angle before moving the sample around to find
                center
        Returns:
            New position, which would be a centred position for the sample

        """

        (x_echantillon, y_echantillon, z_echantillon) = echantillon
        (sampx, sampy, phiy) = sample

        x_echantillon_real = x_echantillon / pixelsPerMm_Hor + sampx.get_position()
        y_echantillon_real = y_echantillon / pixelsPerMm_Hor + sampy.get_position()
        z_echantillon_real = z_echantillon / pixelsPerMm_Hor + phiy.get_position()

        if phiy.get_limits() is not None:
            if z_echantillon_real + phiy.get_position() < phiy.get_limits()[0] * 2:
                log.info(
                    "sample_centring: phiy limits: %s" % str(phiy.get_limits())
                )
                log.info(
                    "sample_centring:  requiring: %s"
                    % str(z_echantillon_real + phiy.get_position())
                )
                log.error("sample_centring: loop too long")

                self.move_motors(sample_centring.SAVED_INITIAL_POSITIONS)
                raise Exception()

        centred_pos = sample_centring.SAVED_INITIAL_POSITIONS.copy()

        centred_pos.update(
            {
                phi.motor: PHI_ANGLE_START,
                sampx.motor: x_echantillon_real,
                sampy.motor: y_echantillon_real,
                phiy.motor: z_echantillon_real,
            }
        )
        logging.getLogger("HWR").info("sample_centring: centring result")

        logging.getLogger("HWR").info(
            "sample_centring: SampX: %s" % x_echantillon_real
        )
        logging.getLogger("HWR").info(
            "sample_centring: SampY: %s" % y_echantillon_real
        )
        logging.getLogger("HWR").info(
            "sample_centring: PhiY: %s" % z_echantillon_real
        )

        return centred_pos


    def move_to_centred(self, centred_pos, motors):
        """Move the computed axes (and omega) as one command and wait for it.

        Only sampx/sampy/phiy/omega: centred_pos also carries the initial
        value of every other centring role, and phiz is the same Smargon
        axis as one of them - moving it would undo the computed value.
        Keyed by the Smargon actuator, not by HO name, so it does not depend
        on how the config files are named.
        """
        targets = {}
        for motor in motors:
            hwobj = getattr(motor, "motor", motor)
            axis = getattr(hwobj, "motor_name", None)
            if axis is None or hwobj not in centred_pos:
                raise RuntimeError("centring: no Smargon axis for %r" % (hwobj,))
            targets[axis] = centred_pos[hwobj]
        if "omega" in targets:  # the same angle, the shortest way
            targets["omega"] = nearest(targets["omega"], self.smargon.get_position("omega"))
        logging.getLogger("HWR").info("Centring: moving to %s", targets)
        self.emit_progress_message("Moving sample to centred position...")
        self.smargon.move_motors(targets, wait=True)

    def px1_center(self, *args, automatic=False):
        """Run one centring: n clicks, n rotations, then the centring move.

        The automatic centring holds the goniometer from its first rotation
        to the end of the move that brings the computed point onto the beam,
        so nothing else can send a command in between. The manual one only
        takes it for each motion (each command is gated): it must not block
        the goniometer while it waits for the user's clicks.
        """
        if automatic:
            with self.smargon.procedure("auto centring"):
                return self._px1_center(*args, automatic=True)
        return self._px1_center(*args, automatic=False)

    def _px1_center(
        self,
        phi,
        phiy,
        phiz,
        sampx,
        sampy,
        pixelsPerMm_Hor,
        pixelsPerMm_Ver,
        beam_x,
        beam_y,
        chi_angle,
        n_points,
        phi_incr,
        sample_type,
        automatic=False,
    ):

        if sample_type.upper() in ["PLATE", "CHIP"]:
            # go back half of the total range
            logging.getLogger("user_level_log").info(
                "centerig in plate mode / n_points %s / incr %s" % (n_points, phi_incr)
            )
            half_range = (phi_incr * (n_points - 1)) / 2.0
            phi.sync_move_relative(-half_range)
        else:
            logging.getLogger("user_level_log").info(
                "centerig in loop mode / n_points %s / incr %s " % (n_points, phi_incr)
            )

        # VARIABLE DEFINITION

        global USER_CLICKED_EVENT

        PHI_ANGLE_START = phi.get_position()
        PhiCamera = 90

        X, Y = [], []
        phi_positions = []

        # The zoom and light were set (and waited for) before the centring:
        # a frame taken entirely after that is all the first image needs.
        self.wait_fresh_frame(frames=3)

        try:

            if automatic and self.finder != "murko":
                self.px1_center_scan()
                centred_pos = sample_centring.SAVED_INITIAL_POSITIONS.copy()
                centred_pos.update({mot.motor: mot.get_position() for mot in (phi, sampx, sampy, phiy)})
                return centred_pos

            # TAKE USER INPUT
            self.scan = self.placed = None
            if automatic:
                self.px1_center_murko(X, Y, phi_positions, phi, n_points, PHI_ANGLE_START, phi_incr)
            else:
                self.px1_center_user_input(X, Y, phi_positions, phi, n_points, PHI_ANGLE_START, phi_incr)

            # COMPUTATIONS
            echantillon = self.px1_center_computations(X, Y, beam_x, beam_y, phi_positions, PhiCamera, n_points)
            (x_echantillon, y_echantillon, z_echantillon) = echantillon

            logging.getLogger("HWR").info(
                "sample_centring: Calculating centred position with"
            )
            logging.getLogger("HWR").info(
                "sample_centring:    / x_ech: %s / y_ech: %s / z_ech: %s"
                % (x_echantillon, y_echantillon, z_echantillon)
            )
            logging.getLogger("HWR").info(
                "sample_centring:    / sampx: %s / sampy: %s / phiy: %s"
                % (sampx.get_position(), sampy.get_position(), phiy.get_position())
            )
            logging.getLogger("HWR").info(
                "sample_centring:    / pixels_per_mm: %s " % (pixelsPerMm_Hor)
            )


            # MOVE MOTORS. The automatic centring ends one rotation after its
            # last image (see px1_center_murko), which may still be turning:
            # use the target, not the readback. The manual one has turned
            # back to the start.
            if automatic:
                final_angle = phi_positions[-1] + phi_incr
            else:
                final_angle = PHI_ANGLE_START
            centred_pos = self.px1_center_move_motors(echantillon, (sampx, sampy, phiy), pixelsPerMm_Hor, final_angle, phi)

            # The point of the centring: bring the computed point onto the
            # beam. Done here, as the last step of the centring itself (and,
            # for the automatic one, inside its goniometer procedure), not in
            # the link callback afterwards where another command could slip
            # in first.
            self.move_to_centred(centred_pos, (sampx, sampy, phiy, phi))

            return centred_pos

        except gevent.GreenletExit:
            logging.getLogger("HWR").debug("sample_centring.py - Centring aborted")

            sample_centring.abort_centring()
            # return None

        except Exception:
            logging.getLogger("HWR").exception("sample_centring: Exception.")
            if automatic:
                raise  # kept by centring_done: the caller may stop the queue

    def set_chip_mode(self, flag):
        self.chip_mode = flag


    def update_backlight(self):
        self.back_light_phase_switch = "ON" if self.px1env_ho.device.currentPhase == "VISUSAMPLE" else "OFF"

    def phase_switch(self):
        if self.back_light_phase_switch == "ON":
            self.px1env_ho.set_phase("VISU_SAMPLE")
        elif self.back_light_phase_switch == "OFF":
            self.px1env_ho.set_phase("DEFAULT")

        self.update_backlight()

    def test_backlight (self):
        if self.back_light_phase_switch == "OFF":
            self.back_light_phase_switch =="ON"
        else:
            self.back_light_switch == "OFF"


    def in_chip_mode(self):
        return self.chip_mode

    def set_phase(self, phase, timeout=None):
        """Sets ENVIRONMENT to selected phase
        """
        translation_to_env = {"TRANSFER" :0,
                              "CENTRING" :1,
                              "COLLECT" : 2,
                              "DEFAULT" : 3,
                              "VISU_SAMPLE" : 8 }


        # Always through goto_phase, never straight into px1env_ho.cmds: the
        # supervisor refuses a phase command while it is MOVING, and a phase
        # change moves the Smargon - goto_phase waits for both and holds the
        # goniometer gate meanwhile. The int mapping above is already
        # EnvironmentPhase's, so this is like for like.
        # strip: PHASE_CENTRING is "CENTRING " (trailing space)
        self.px1env_ho.goto_phase(translation_to_env[phase.strip()], timeout or 60)
        self.update_backlight()
        # The supervisor leaves the light at its own (dim) level: the zoom's
        # level, as prepare_centring does
        if phase.strip() in ("CENTRING", "VISU_SAMPLE"):
            self.light_arm._adjust_light_level()

    # Supervisor phase (currentPhase, "_" and spaces dropped) -> phase_list
    env_phases = {
        "TRANSFER": GenericDiffractometer.PHASE_TRANSFER,
        "CENTRING": GenericDiffractometer.PHASE_CENTRING,
        "COLLECT": GenericDiffractometer.PHASE_COLLECTION,
        "DEFAULT": GenericDiffractometer.PHASE_DEFAULT,
        "VISUSAMPLE": "VISU_SAMPLE",
    }

    def _env_phase_changed(self, env_phase):
        """current_phase (get_current_phase) and phaseChanged for the web
        client follow the supervisor; any other supervisor phase is UNKNOWN."""
        key = str(env_phase).replace("_", "").replace(" ", "").upper()
        self.current_phase = self.env_phases.get(key, GenericDiffractometer.PHASE_UNKNOWN)
        self.emit("phaseChanged", (self.current_phase,))

    def prepare_centring(self, timeout=20):
        # goto_centring_phase blocks until the supervisor has stopped moving
        # (PX1Environment._run_phase); readyForCentring can trail it.
        self.px1env_ho.goto_centring_phase()
        wait_until(self.px1env_ho.ready_for_centring, timeout, what="CENTRING phase")
        self.light_arm._adjust_light_level()

    def mount_finished(self, wash=False):
        """After a transfer: supervisor to CENTRING, then phiy to the pin length.

        Called by PX1Cryotong._do_load inside the sample-load goniometer
        procedure. A failure here is shown to the operator but does not fail the
        mount: the pin is on the goniometer either way.
        """
        log = logging.getLogger("HWR")
        self.scan = self.placed = self.empty = None  # they were the last sample's
        self.last_way = 1
        try:
            log.info("[mount] supervisor -> CENTRING")
            self.prepare_centring()
            if not wash:
                self.move_pin_length()
            log.info("[mount] goniometer ready for centring")
        except Exception:
            logging.getLogger("user_level_log").exception(
                "Sample mounted, but CENTRING phase / pin length move failed"
            )

    def move_pin_length(self):
        goto = float(self.px1conf_ho.get_pin_length())
        if abs(goto) > 4:
            logging.getLogger("HWR").warning(
                "[mount] pin length position %s looks too big, phiy not moved", goto
            )
            return
        logging.getLogger("HWR").info("[mount] phiy -> pin length %s", goto)
        self.motor_hwobj_dict["phiy"].move(goto, wait=True)

    def smargon_state_changed(self, value):
        if value != self.smargon_state:
            if value != self.smargon_state:
                self.smargon_state = value
                self.emit("minidiffStateChanged",(value,))

    def is_ready(self):
        val = str(self.smargon._state_chan.get_value())
        return val == "STANDBY"

    def get_pixels_per_mm(self):
        position = self.zoom.get_value()
        x= float(self.zoom.positions[position]['calibrationData']['pixelsPerMmY'])
        y= float(self.zoom.positions[position]['calibrationData']['pixelsPerMmZ'])

        self.pixels_per_mm_x = x
        self.pixels_per_mm_y = y
        return GenericDiffractometer.get_pixels_per_mm(self)

    def update_zoom_calibration(self):
        self._update_zoom_calibration()
        if 0 not in [self.pixels_per_mm_x, self.pixels_per_mm_y]:
            self.emit("pixelsPerMmChanged", ((self.pixels_per_mm_x, self.pixels_per_mm_y),))

    def update_pixels_per_mm(self):
        self.update_zoom_calibration()

    def _update_zoom_calibration(self):
        """
        """
        if 'zoom' not in self.motor_hwobj_dict:
            # not initialized yet
            return
        zoom_motor = self.motor_hwobj_dict['zoom']
        self.get_pixels_per_mm()

        props = zoom_motor.get_properties()["calibrationData"]

        if props is None:
            logging.getLogger("HWR").debug("PX1MiniDiff. no valid zoom position. calibration is invalid")
            return

        if 'pixelsPerMmZ' in props.keys() and 'pixelsPerMmY' in props.keys():
            self.pixels_per_mm_x = float(props['pixelsPerMmY'])
            self.pixels_per_mm_y = float(props['pixelsPerMmZ'])
        else:
            self.pixels_per_mm_x = 0
            self.pixels_per_mm_y = 0

        if 'arrowStep' in props.keys():
            self.arrow_step = float(props['arrowStep']) / 1000  # in zoom.xml value is in microns
        else:
            self.arrow_step =  self.default_arrow_step

        # log.debug("  - arrow step for this zoom is %s mm" % self.arrow_step)

        if 'beamPositionX' in props.keys() and 'beamPositionY' in props.keys():
            self.beam_x = float(props['beamPositionX'])
            self.beam_y = float(props['beamPositionY'])


    def px1_manual_centring(self, sample_info=None, wait_result=None):
        """
        """
        self.emit_progress_message("Manual 3 click centring...")
        logging.getLogger("HWR").debug("   starting manual 3 click centring. phiy is %s" % str(self.centring_phiy))

        centring_points = self.px1conf_ho.get_centring_points()
        centring_phi_incr = self.px1conf_ho.get_centring_phi_increment()
        centring_sample_type = self.px1conf_ho.get_centring_sample_type()
        self.current_centring_procedure = \
                self.px1_start({"phi": self.centring_phi,
                                 "phiy": self.centring_phiy,
                                 "sampx": self.centring_sampx,
                                 "sampy": self.centring_sampy,
                                 "phiz": self.centring_phiz },
                                 self.pixels_per_mm_x,
                                 self.pixels_per_mm_y,
                                 self.beam_position[0],
                                 self.beam_position[1],
                                 n_points=centring_points, phi_incr=centring_phi_incr, sample_type=centring_sample_type)

        self.current_centring_procedure.link(self.centring_done)

    def px1_automatic_centring(self, sample_info=None, loop_only=False, wait_result=None):
        """
        """
        self.emit_progress_message("Automatic centring...")
        logging.getLogger("HWR").debug("Starting automatic centring. phiy is %s" % str(self.centring_phiy))

        centring_points = self.px1conf_ho.get_centring_points()
        centring_phi_incr = self.px1conf_ho.get_centring_phi_increment()
        centring_sample_type = self.px1conf_ho.get_centring_sample_type()
        self.current_centring_procedure = self.px1_start(
            {
                "phi": self.centring_phi,
                "phiy": self.centring_phiy,
                "sampx": self.centring_sampx,
                "sampy": self.centring_sampy,
                "phiz": self.centring_phiz,
            },
            self.pixels_per_mm_x,
            self.pixels_per_mm_y,
            self.beam_position[0],
            self.beam_position[1],
            n_points=centring_points,
            phi_incr=centring_phi_incr,
            sample_type=centring_sample_type,
            automatic=True,
        )

        self.current_centring_procedure.link(self.centring_done)
        """
        right now need to link murko with host, port, import and
        set env variables to find paths

        current version doesn't do zooms and does only 1 time 3 takes to center
        """

        """
        if (HWR.beamline.diffractometer.zoom.get_value() != "zoom1"):
            HWR.beamline.diffractometer.zoom.goto_position('zoom1')
        if (HWR.beamline.diffractometer.zoom.get_value() != "zoom4"):
            HWR.beamline.diffractometer.zoom.goto_position('zoom4')
        """


    # ------------------------------------------------------------------
    # One centring at a time. A centring is a job that can be waited on:
    # the queue must never send a second one while the first still turns
    # the goniometer (and must not change the zoom under it either).
    # ------------------------------------------------------------------

    def emit_centring_started(self, method):
        self.last_centring_error = None
        self._centring_idle.clear()
        GenericDiffractometer.emit_centring_started(self, method)

    def emit_centring_successful(self):
        try:
            GenericDiffractometer.emit_centring_successful(self)
        except Exception:
            # The generic code clears the method only at its very end: an
            # error on the way would leave "already in centring method" in
            # place and refuse every later centring.
            log.exception("PX1MiniDiff: could not report the centred position")
            self.centring_status = {"valid": False}
            self.current_centring_method = None
            self.current_centring_procedure = None
        finally:
            self._centring_idle.set()

    def emit_centring_failed(self):
        try:
            GenericDiffractometer.emit_centring_failed(self)
        finally:
            self._centring_idle.set()

    def is_centring(self):
        return not self._centring_idle.is_set()

    def wait_centring_done(self, timeout=None):
        """True once no centring runs (including the final motor move)."""
        return self._centring_idle.wait(timeout)

    def start_centring_method(self, method, sample_info=None, wait=False):
        """Start a centring, unless one is already running.

        A running centring is never interrupted and no second command is
        sent: it is logged and dropped. One exception: a procedure that is
        already dead (just cancelled, or just finished) only waits for its
        centring_done callback, which the hub runs on its next turn - the web
        client cancels and restarts a manual centring back to back.
        """
        if self.is_centring():
            procedure = self.current_centring_procedure
            if procedure is not None and procedure.dead:
                self.wait_centring_done(timeout=30)
            if self.is_centring():
                logging.getLogger("HWR").warning(
                    "PX1MiniDiff: a centring (%s) is still running, not starting %s",
                    self.current_centring_method,
                    method,
                )
                return

        GenericDiffractometer.start_centring_method(
            self, method, sample_info=sample_info, wait=wait
        )
        if wait:
            # px1_*_centring ignore wait_result: honour it here instead.
            self.wait_centring_done()

    def _zoom_member(self, zoom):
        """The zoom VALUES member for 'zoom2', 'Zoom 2' or the enum itself.

        TangoDCMotorWPositions names its members P0..P9 (values 'Zoom 1'..),
        TangoMotorWPositions uses the username for both, so VALUES['zoom2']
        works with neither; match on the normalised name or value instead.
        """
        norm = _norm_zoom
        wanted = norm(getattr(zoom, "value", zoom))
        positions = {norm(name) for name in getattr(self.zoom, "positions", {})}
        for member in self.zoom.VALUES:
            if norm(member.value) not in positions and norm(member.name) not in positions:
                continue  # MOVING, FAULT, UNKNOWN ...
            if wanted in (norm(member.value), norm(member.name)):
                return member
        raise ValueError("PX1MiniDiff: unknown zoom position %r" % (zoom,))

    def _zoom_readback(self):
        """The zoom position the hardware reports, not the one last commanded.

        TangoMotorWPositions (the class proxima1's zoom.xml, with usernames
        zoom1.., is written for) returns the last *commanded* name from
        get_value() once _set_value has run, and derives READY from it: both
        would pass the instant the command is sent. Its current_zoom channel
        is the real readback. TangoDCMotorWPositions' get_value() already
        reads the encoder.
        """
        channel = getattr(self.zoom, "_zoom_position", None)
        if channel is not None:
            raw = channel.get_value()
            resolve = getattr(self.zoom, "name_from_readback", None)
            # None between positions, so a move is only done on arrival.
            return resolve(raw) if resolve else raw
        return self.zoom.get_value()

    def _zoom_at(self, member):
        current = self._zoom_readback()
        current = getattr(current, "value", current)
        if _norm_zoom(current) in (_norm_zoom(member.value), _norm_zoom(member.name)):
            return True

        # A numeric readback: the encoder offset, or a 1-based position index.
        try:
            position = float(current)
        except (TypeError, ValueError):
            return False
        names = list(self.zoom.positions)
        key = next(
            (n for n in names if _norm_zoom(n) in (_norm_zoom(member.value), _norm_zoom(member.name))),
            None,
        )
        if key is None:
            return False
        offset = self.zoom.positions[key].get("offset")
        delta = float(getattr(self.zoom, "delta", 5) or 5)
        if offset is not None and abs(position - float(offset)) <= delta:
            return True
        return position == names.index(key) + 1

    def _zoom_ready(self):
        # The raw Tango state where the class keeps one (TangoMotorWPositions
        # derives get_state() from the commanded name, see _zoom_readback).
        channel = getattr(self.zoom, "_chnState", None)
        if channel is not None:
            raw = str(channel.get_value()).upper()
            return not any(s in raw for s in ("MOVING", "RUNNING", "FAULT", "ALARM"))
        state = self.zoom.get_state()
        return state == self.zoom.STATES.READY or str(
            getattr(state, "name", state)
        ).upper() in ("READY", "ON", "STANDBY")

    def move_zoom(self, zoom, timeout=30):
        """Move the zoom to a predefined position and wait until it is there.

        The readback is polled (the Tango channels poll at 1 s), so waiting on
        the state alone would pass before the motor has even started.
        """
        member = self._zoom_member(zoom)
        if self._zoom_at(member) and self._zoom_ready():
            # Never read yet if the zoom has not moved since the start
            self.update_zoom_calibration()
            return True

        t0 = time.time()
        self.zoom._set_value(member)
        reached = wait_until(
            lambda: self._zoom_at(member) and self._zoom_ready(),
            timeout,
            what="zoom %s" % member.value,
        )
        log.debug("PX1MiniDiff: zoom %s reached in %.1f s", member.value, time.time() - t0)
        if reached:
            # The centring reads pixels/mm once, when it starts: make sure they
            # are the new zoom's, not whatever the last signal left behind.
            try:
                self.update_zoom_calibration()
            except Exception:
                log.exception("PX1MiniDiff: zoom calibration update failed")
            # And it starts lit at the new zoom's level (waited for)
            self.light_arm._adjust_light_level()
        return reached

    def wait_fresh_frame(self, frames=2, timeout=3):
        """Wait until the camera has published `frames` new images.

        After a motor move, the last image in redis may predate the end of the
        move. Two new frame ids guarantee one exposed entirely afterwards.
        Returns False (and does not wait) when the camera has no frame
        counter, so a different camera module never blocks the pipeline.
        """
        try:
            cam = camera()
            first = cam.get_image_id()
        except Exception:
            log.debug("PX1MiniDiff: camera has no frame counter", exc_info=True)
            return False
        if first is None:
            return False

        seen = [first]

        def advanced():
            current = cam.get_image_id()
            if current != seen[-1]:
                seen.append(current)
            return len(seen) > frames

        return wait_until(advanced, timeout, period=0.02, what="fresh camera frame")

    def centring_motor_moved(self, pos):
        """
        """
        #if time.time() - self.centring_time > 4.0:
        #    self.invalidate_centring()
        self.emit_diffractometer_moved()

    def centring_done(self, centring_procedure, XYZcombined=True):
        """Report the end of a centring.

        The centring greenlet has already moved the sample to the centred
        position (see _px1_center); this only reports the result.
        """
        logging.getLogger("HWR").debug("Diffractometer: centring procedure done.")
        try:
            motor_pos = centring_procedure.get()
            if isinstance(motor_pos, gevent.GreenletExit):
                raise motor_pos
        except BaseException as ex:  # a cancel arrives as GreenletExit
            logging.exception("Could not complete centring")
            self.last_centring_error = ex
            self.emit_centring_failed()
            return

        if motor_pos is None:
            # px1_center swallows its own errors (a failed move included) and
            # returns None. Report it, or current_centring_method stays set
            # and every later centring is refused as "already in centring
            # method".
            logging.getLogger("HWR").warning(
                "Diffractometer: centring returned no position"
            )
            self.emit_centring_failed()
            return

        if self.current_centring_method == GenericDiffractometer.CENTRING_METHOD_AUTO:
            self.emit("newAutomaticCentringPoint", motor_pos)

        self.centring_time = time.time()
        self.emit_centring_successful()
        self.emit_progress_message("")
        self.ready_event.set()

    def move_to_beam(self, x,y, omega=None):

        if not (self.beam_x and self.beam_y):
            self.update_zoom_calibration()


        phi_angle = self.get_omega_position()

        mot_y = self.motor_hwobj_dict.get("sampy")
        mot_x = self.motor_hwobj_dict.get("sampx")
        mot_phiy = self.motor_hwobj_dict.get("phiy")

        dx = (x-self.beam_x) / self.pixels_per_mm_x
        dy = (y-self.beam_y) / self.pixels_per_mm_y

        d_sy = math.cos(math.radians(phi_angle)) * dy
        d_sx = math.sin(math.radians(phi_angle)) * dy

        d_phiy = -dx

        # One command for the three axes, not three back to back.
        self._move_relative_batch(((mot_phiy, d_phiy), (mot_x, d_sx), (mot_y, d_sy)))

    def _move_relative_batch(self, moves, wait=False):
        """Relative moves of several Smargon axes as ONE gated command."""
        self.smargon.move_motors_relative(
            {mot.motor_name: delta for mot, delta in moves}, wait=wait
        )

    def move_to_centred_position(self, centred_position):
        """
        """
        self.move_to_motors_positions(centred_position)

    def move_to_motors_positions(self, motors_positions, wait=False):
        """
        """
        self.emit_progress_message("Moving to motors positions...")
        if wait:
            # In this greenlet: a waited move spawned elsewhere would wait
            # for the goniometer gate this greenlet may be holding.
            self.move_motors(motors_positions)
            self.emit_progress_message("")
            return
        self.move_to_motors_positions_procedure = gevent.spawn(\
             self.move_motors, motors_positions)

        self.move_to_motors_positions_procedure.link(self.move_motors_done)

    def move_omega_relative(self, relative_pos, wait=True):
        omega_mot = self.motor_hwobj_dict.get("phi")
        omega_mot.sync_move_relative(relative_pos, wait)

    def move_omega(self, target_position):
        omega_mot = self.motor_hwobj_dict.get("phi")
        omega_mot.sync_move(target_position)

    def wait_device_ready(self, timeout=30):
        """Wait until the goniometer's last command has completely finished.

        Not just STANDBY: the Smargon drops to STANDBY between the legs of
        one motion (see Smargon.wait_settled).
        """
        self.smargon.wait_settled(timeout)

    wait_ready = wait_device_ready

    def move_motors(self, motor_positions, timeout=15):
        """
        Moves diffractometer motors to the requested positions, as one
        goniometer command (chi, which needs its own velocity sequence,
        right after it, inside the same procedure).

        :param motors_dict: dictionary with motor names or hwobj
                            and target values.
        :type motors_dict: dict
        """
        if isinstance(motor_positions, CentredPosition):
            motor_positions = motor_positions.as_dict()

        targets = {}
        chi = []
        # phiz is the same Smargon axis as sampy (or sampx): let the real
        # role win, whatever the dict order.
        items = sorted(motor_positions.items(), key=lambda kv: kv[0] == "phiz")
        for key, position in items:
            motor = self.motor_hwobj_dict.get(key) if isinstance(key, str) else key
            if motor is None or position is None or motor is self.zoom:
                continue
            axis = getattr(motor, "motor_name", None)
            if axis is None:
                logging.getLogger("HWR").warning(
                    "PX1MiniDiff.move_motors: %r is not a Smargon axis, not moved", key
                )
                continue
            if axis == "chi":
                chi.append((motor, position))
            elif axis not in targets:
                targets[axis] = float(position)

        if "omega" in targets:  # the same angle, the shortest way
            targets["omega"] = nearest(targets["omega"], self.smargon.get_position("omega"))
        with self.smargon.procedure("move motors"):
            self.smargon.move_motors(targets, wait=True)
            for motor, position in chi:
                motor.move(position, wait=True)
        self.update_zoom_calibration()

    def motor_positions_to_screen(self, centred_positions_dict):
        """
        """
        self.update_zoom_calibration()
        if None in (self.pixels_per_mm_x, self.pixels_per_mm_y):
            return 0, 0

        sampx_c = centred_positions_dict['sampx']
        sampy_c = centred_positions_dict['sampy']
        phiy_c = centred_positions_dict['phiy']

        if None in [sampx_c, sampy_c, phiy_c]:
            log.debug("Cannot calculate motors to screen")
            return

        beam_x = self.beam_position[0]
        beam_y = self.beam_position[1]

        phi_angle = self.get_omega_position()

        # The collect server rasters the mesh on the Smargon x/y/z axes, on
        # top of the offsets (zero_sgonaxis puts them back to 0 after it):
        # the sample is at offset + x/y/z. The last polled values: no device
        # read, and not get_position, which would update the cache
        # Smargon.position_changed compares against.
        x, y, z = (
            self.smargon.motor_channels[axis].value or 0.0
            for axis in ("x", "y", "z")
        )
        sampx_pos = self.motor_hwobj_dict['sampx'].get_position() + z
        sampy_pos = self.motor_hwobj_dict['sampy'].get_position() + y
        phiy_pos = self.motor_hwobj_dict['phiy'].get_position() + x

        sampx = sampx_c -sampx_pos
        sampy = sampy_c -sampy_pos
        phiy = (phiy_c - phiy_pos)

        cosphi = math.cos(math.radians(phi_angle))
        sinphi = math.sin(math.radians(phi_angle))

        dx = sampx * cosphi - sampy * sinphi
        dy = sampx * sinphi + sampy * cosphi

        x = beam_x - (phiy * self.pixels_per_mm_x)
        y = beam_y + dy * self.pixels_per_mm_y

        return x, y

    def get_centred_point_from_coord(self, x, y, return_by_names=None):
        if not self.beam_x or not self.beam_y:
            self.update_zoom_calibration()


        dx = (x - self.beam_x) / self.pixels_per_mm_x
        dy = (y - self.beam_y) / self.pixels_per_mm_y

        motor_pos = self.get_motor_positions()
        phi_angle = motor_pos["omega"]
        sampx = motor_pos["sampx"]
        sampy = motor_pos["sampy"]
        phiy = motor_pos["phiy"]
        phiz = motor_pos["phiz"]

        cosphi = math.cos(math.radians(phi_angle))
        sinphi = math.sin(math.radians(phi_angle))

        # The point in the camera plane: the horizontal offset is along the
        # rotation axis (phiy) only, the vertical one is shared by sampx and
        # sampy by the omega angle - as move_to_beam does. Putting dx into
        # sampx/sampy as well gave the point a depth, invisible at this omega
        # but wrong in projection at any other.
        dsampx = dy * sinphi
        dsampy = dy * cosphi

        sampx += dsampx
        sampy += dsampy

        phiy = phiy - dx
        phiz = sampy # they are the same motor in PX1

        ret_dict = {"phi":  phi_angle,
                    "phiy":  phiy,
                    "phiz":  phiz,
                    "sampx":  sampx,
                    "sampy":  sampy}
        return ret_dict

    def get_motor_positions(self, motor_names=None):

        motor_pos = {}
        mots = [mot for n, mot in self.motor_hwobj_dict.items() if not n == "zoom"]
        for motor in mots:
            motor_pos[motor.name().replace("/", "")] = motor.get_position()
        return motor_pos

    def get_phi_position(self):
        mot = self.motor_hwobj_dict.get("phi", None)
        if mot is not None:
            pos = mot.get_position()
            return pos
        else:
            return None

    get_omega_position = get_phi_position

    def get_osc_limits(self):
        # FOR CHIP TESTS
        return [-20,20]

    def get_scan_limits(self, speed=1, num_images=2, exp_time=0.3):
        # FOR CHIP TESTS
        return [-20,20], 0.3

### start arrow methods
    def go_up(self):
        phi_angle = self.get_omega_position()
        mot_y = self.motor_hwobj_dict.get("sampy")
        mot_x = self.motor_hwobj_dict.get("sampx")

        d_sy = math.cos(math.radians(phi_angle)) * self.arrow_step
        d_sx = math.sin(math.radians(phi_angle)) * self.arrow_step

        self._move_relative_batch(((mot_x, d_sx), (mot_y, d_sy)))

    def go_down(self):
        phi_angle = self.get_omega_position()

        mot_y = self.motor_hwobj_dict.get("sampy")
        mot_x = self.motor_hwobj_dict.get("sampx")
        d_sy = -math.cos(math.radians(phi_angle)) * self.arrow_step
        d_sx = -math.sin(math.radians(phi_angle)) * self.arrow_step

        self._move_relative_batch(((mot_x, d_sx), (mot_y, d_sy)))


    def go_right(self):
        mot = self.motor_hwobj_dict.get("phiy")
        mot.move_relative(self.arrow_step)

    def go_left(self):
        mot = self.motor_hwobj_dict.get("phiy")
        mot.move_relative(-self.arrow_step)
### end arrow methods

def test_hwo(hwo):
    print ("Current positions are:")
    current_pos = hwo.get_motor_positions()
    for motor in current_pos.keys():
        print ("% 10s" % motor, current_pos[motor])
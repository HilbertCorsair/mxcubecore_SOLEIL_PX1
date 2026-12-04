# Data viewer

The data viewer shows collected diffraction frames in the web client
(the *Data vis.* tab of mxcubeweb).
Users open a dataset of the session, step or play through its frames,
sum several frames into one image, adjust the colour levels,
and select an area of the detector to see its pixels as a 3D surface.
While a collection runs, the tab can follow it and show each new image as it is written.

The hardware object is {py:class}`mxcubecore.HardwareObjects.DataViewer.DataViewer`.
It does no hardware control: it reads files.

## Supported data

The viewer reads **NXmx HDF5** datasets as the DECTRIS file writer produces them
(EIGER, EIGER2, PILATUS4):

- a master file `<name>_master.h5`, with the geometry, the pixel mask and the
  detector settings in `/entry/instrument/detector`,
- data files `<name>_data_NNNNNN.h5`, each holding a block of frames in
  `/entry/data/data`, linked from the master as `/entry/data/data_NNNNNN`.

Frames compressed with bitshuffle/LZ4 (the DECTRIS default) are read through
[hdf5plugin](https://pypi.org/project/hdf5plugin/).
Frames are numbered from 1, as by the detector.

What the viewer reads from the master file, and the value it uses when an entry is missing:

| Entry (`/entry/...`)                                                                | Used for                     | When missing          |
| ----------------------------------------------------------------------------------- | ---------------------------- | --------------------- |
| `data/data_NNNNNN`                                                                  | the frames                   | (required)            |
| `instrument/detector/detectorSpecific/nimages`, `ntrigger`                          | number of frames             | frames in the files   |
| `instrument/detector/detectorSpecific/pixel_mask`                                   | gaps and dead pixels         | nothing masked        |
| `instrument/detector/detectorSpecific/countrate_correction_count_cutoff`            | overload level               | largest integer value |
| `instrument/detector/beam_center_x`, `beam_center_y`                                | beam centre (pixels)         | detector centre       |
| `instrument/detector/detector_distance`, `x_pixel_size`, `beam/incident_wavelength` | resolution rings             | 100 mm, 75 µm, 1 Å    |
| `sample/goniometer/omega`, `omega_range_average`                                    | rotation angle of each frame | not shown             |

## How it works

```mermaid
flowchart LR
    B["Browser<br/>Data vis. tab"] -- "HTTP /dataviewer/*" --> W["mxcubeweb<br/>dataviewer routes"]
    W -- "call(name, path, ...)" --> H["DataViewer<br/>hardware object"]
    H -- "pipe, pickle" --> P1["worker 1"]
    H -- "pipe, pickle" --> P2["worker 2"]
    P1 -- "shared memory" --> D1["decode processes"]
    P1 --> F[("HDF5 files")]
    D1 --> F
    H -- "liveFrame" --> A["DataViewerAdapter"]
    A -- "socket.io data_viewer_live" --> B
```

### Decoding off the server process

h5py holds the Python GIL while it decompresses a frame
(about 0.3 s for an EIGER 16M frame).
Done in the MXCuBE server, this would freeze every client and every hardware object
for that time. The hardware object therefore keeps a few **worker processes**
(`dataviewer/worker.py`, `workers` in the configuration) and sends them requests over
pipes. The pipes are cooperative under gevent, so a request that waits for a worker
does not block anything else. A worker that dies or times out (60 s) is replaced.

Requests are **routed** by their first arguments: dataset, first frame and number of
frames. The image, histogram, crops and spots of one sum always go to the same
worker, which decodes the sum once and answers the other requests from its cache.
Different sums are decoded in parallel by different workers.

Each worker caches up to 8 open master files and about 600 MB of decoded sums
(an EIGER 16M sum takes about 73 MB as float32), dropping the oldest first.
A master file that changes on disk is opened again. A frame that the open master
does not know yet (a collection still running) is retried once on a freshly read
master, since NFS can report an old modification time for a while.

### Sums of frames

The viewer shows the sum of a few frames (10 by default), which brings out weak
spots. Frames are added as integers (`uint32`, or `uint64` for 32-bit data),
then capped at the overload level times the number of frames.
Masked pixels (detector gaps, dead pixels) are kept apart and shown in a separate
colour.

With `decode_processes` above 1, each worker splits the frames of a sum between that
many child processes. Each child decodes its share and adds it into its own slot of an
array in shared memory (`/dev/shm`). No decoded frame goes through a pipe, which would
be slower than decoding in one process. A single frame is decoded in the worker itself.

### The image sent to the browser

The browser gets the whole sum at full resolution in one response, never a
low-resolution preview first. To keep that small:

- each pixel is a little-endian `uint32` (masked pixels `0xFFFFFFFF`),
- the pixels are stored by **byte plane**: all lowest bytes first, then the second
  bytes, and so on. The upper planes are nearly all zeros and compress to almost
  nothing,
- the planes are deflated in parallel threads and joined into one gzip stream,
  as `pigz` does.

An EIGER 16M sum of 10 frames is about 7 MB instead of 73 MB as float32.
The web server sends it with `Content-Encoding: gzip`, so the browser inflates it
natively, and `X-Shape: rows,cols` and `X-Encoding: u4-planes` headers.

### Levels, spots and the 3D view

- **Histogram.** Sums are integers, so one `bincount` gives both a log-spaced
  histogram of the valid non-zero pixels and the exact 50, 90, 99 and 99.9
  percentiles. The web client uses a percentile as the default top of the colour scale.
  The histogram is computed beside the packing, once per sum.
- **Spots.** A simple local-maximum picker (`dataviewer/spots.py`) marks pixels well
  above their local background. It is meant for display only: it does not score
  images or estimate resolution.
- **Areas.** A selected area (up to 256×256 pixels) is sent as raw float32 (`/roi`).
  The client draws it as a 3D surface and can rock through neighbouring frames.

### Working ahead

- After an image is served, the next sum (the following frames) is prepared in the
  background, so stepping forward is nearly instant.
- During a collection, the newest sum is prepared as soon as a data file is announced.
  Only the latest one is kept: announcements that arrive while one is being prepared
  replace it, so a fast collection never queues work for old frames.

(data-viewer-live)=

### Following a collection

The viewer announces every **data file** once it is complete,
with the `liveFrame` signal:

```python
{
    "master": "/data/.../x_1_master.h5",
    "data_file": "/data/.../x_1_data_000003.h5",
    "first": 201,
    "last": 300,
}  # frames held by the file
```

The web server forwards it to the clients as the socket.io event `data_viewer_live`
(namespace `/hwr`). A client that follows the collection then opens the sum
ending on frame `last`.

The viewer learns about data files in two ways, which can be used together:

- **From the collect hardware object** (`follow_collect`). On
  `collectOscillationStarted`, the viewer takes the master file name from the
  collection's `fileinfo` (see `master_file`). It then watches the directory for
  `<name>_data_*.h5` files until `collectOscillationFinished` or
  `collectOscillationFailed`. A file is announced when a newer file exists, when it has
  not changed for one second, or when the collection has ended. Nothing else is needed
  from the collect object.
- **From a Redis channel** (`redis_host`). Some beamlines run a service that publishes
  every data file the detector writes, as JSON. The viewer subscribes to the channel
  and announces each file one second after its message, which leaves the writer time
  to close it.

All announcements go through
{py:meth}`~mxcubecore.HardwareObjects.DataViewer.DataViewer.announce`,
which another hardware object can also call.

### Which files can be read

Paths come from the browser, so every request is checked. A dataset can be read only
if its real path (symbolic links resolved) is under one of the `data_roots`, or
under the session's image directory
(`HWR.beamline.session.get_base_image_directory()`). Other paths are answered with
`403 Forbidden`.

## Configuration, step by step

### 1. Install the optional dependencies

```shell
pip install "mxcubecore[dataviewer]"
```

This installs h5py and hdf5plugin. The Redis client, used only for a Redis feed,
is already installed with mxcubecore (a dependency of mxcube-video-streamer).

### 2. Write the configuration file

Create `data-viewer.yml` in your configuration directory:

```yaml
%YAML 1.2
---
class: mxcubecore.HardwareObjects.DataViewer.DataViewer
configuration:
  # Directories whose datasets may be opened, besides the session directory.
  data_roots:
    - /data/visitor
    - /data/inhouse
  # Decoding processes, and decode processes per worker for sums.
  workers: 2
  decode_processes: 3
  # Frames summed into one image by default.
  default_sum: 10
  # Live follow: from the collect hardware object...
  follow_collect: true
  master_file: "{prefix}_{run_number}_master.h5"
  # ...and/or from a Redis channel (leave redis_host out to disable it).
  redis_host: detector-control.example.org
  redis_port: 6379
  redis_channel: dectris-frames
  master_key: master
  data_file_key: frame
```

| Option             | Default                             | Meaning                                                                                                                                                                          |
| ------------------ | ----------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `data_roots`       | `[]`                                | Directories whose datasets may be read. The session image directory is always allowed.                                                                                           |
| `workers`          | `2`                                 | Worker processes. Each decodes one sum at a time and caches up to about 600 MB. Two or three suit a single user. More help when several clients browse different frames.         |
| `decode_processes` | `3`                                 | Child processes per worker that decode the frames of a sum in parallel. `0` or `1` decodes in the worker. Keep `workers × decode_processes` at or below the number of CPU cores. |
| `default_sum`      | `10`                                | Frames summed into one image when a tab opens. Also the sum prepared ahead during a collection.                                                                                  |
| `follow_collect`   | `true`                              | Announce the data files of the collections run by `HWR.beamline.collect`.                                                                                                        |
| `master_file`      | `"{prefix}_{run_number}_master.h5"` | Master file name of a collection, formatted with the collection's `fileinfo` (`prefix`, `run_number`, `directory`, ...). Match it to your detector's file naming.                |
| `redis_host`       | none                                | Redis server that publishes data files. No Redis subscription without it.                                                                                                        |
| `redis_port`       | `6379`                              | Port of that server.                                                                                                                                                             |
| `redis_channel`    | `"dectris-frames"`                  | Channel the data file messages are published on.                                                                                                                                 |
| `master_key`       | `"master"`                          | Key of the master file path in a message.                                                                                                                                        |
| `data_file_key`    | `"frame"`                           | Key of the data file path in a message.                                                                                                                                          |

The configuration can also be written in XML, with the options as elements:

```xml
<object class="DataViewer">
  <workers>2</workers>
  <redis_host>detector-control.example.org</redis_host>
</object>
```

### 3. Add it to the beamline

Add the role `data_viewer` to the beamline configuration file
(`objects:` in `beamline.yaml`, `_objects:` in an older `beamline_config.yml`):

```yaml
objects:
  !!omap
  # ...
  - collect: mxcollect.yaml
  - data_viewer: data-viewer.yml
```

The viewer is then `HWR.beamline.data_viewer`. mxcubeweb shows the *Data vis.* tab
only when this role exists.

### 4. Choose how to follow collections

- **Collect signals** need nothing more than `follow_collect: true` (the log then
  shows `DataViewer: following the collections of collect`), provided
  `master_file` gives the name of the master file your detector writes. With the
  default, a collection with prefix `lyso` and run number 2 in `/data/visitor/mx1/`
  is followed as `/data/visitor/mx1/lyso_2_master.h5`, with data files
  `lyso_2_data_000001.h5`, `lyso_2_data_000002.h5`, ...
- **Redis**: set `redis_host`, and `redis_channel` and the keys if your messages
  differ. A message is a JSON object holding the master and the data file:
  ```json
  {"master": "/data/visitor/mx1/lyso_2_master.h5",
   "frame": "/data/visitor/mx1/lyso_2_data_000003.h5"}
  ```
  To test it, publish one by hand:
  ```shell
  redis-cli -h detector-control.example.org publish dectris-frames \
    '{"master": "/data/visitor/mx1/lyso_2_master.h5", "frame": "/data/visitor/mx1/lyso_2_data_000003.h5"}'
  ```
  The viewer logs `DataViewer: following dectris-frames on <host>` once subscribed,
  and retries with a growing delay while the server cannot be reached.

### 5. Shared file systems

- HDF5 file locking is turned off in the workers (`HDF5_USE_FILE_LOCKING=FALSE`):
  the detector may still be writing the files, and locking often fails on NFS.
- The account running MXCuBE needs read access to the data.
- NFS may show a new file a little late. The viewer waits for files to settle, and
  re-reads a master file that does not know a frame yet.

### 6. Check that it works

1. Make a small test dataset in a directory the viewer may read:
   ```shell
   python -m mxcubecore.HardwareObjects.dataviewer.synth /data/visitor/test
   ```
1. Start MXCuBE, open the *Data vis.* tab and pick `synth_1`.
1. Use the troubleshooting table if something goes wrong:

| Symptom                                                               | Cause                                                                                    |
| --------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| No *Data vis.* tab                                                    | No `data_viewer` role in the beamline configuration, or it failed to load (see the log). |
| `503 no data_viewer configured`                                       | Same as above.                                                                           |
| `403 ... outside the data directories`                                | The dataset is not under `data_roots` or the session directory.                          |
| `404 ... not found`                                                   | No such file.                                                                            |
| `416`                                                                 | Frame beyond the dataset, or an area outside the detector.                               |
| `422 ModuleNotFoundError: No module named 'h5py'` (or `'hdf5plugin'`) | The optional dependencies are missing: see step 1.                                       |
| `422 ...` (other)                                                     | The file could not be read as NXmx; the message says why.                                |
| No live follow                                                        | Check `master_file` against the file names, or the Redis log lines.                      |

## Reference

{py:class}`~mxcubecore.HardwareObjects.DataViewer.DataViewer` methods used by the web server:

- `call(name, path, *args)`: run a worker function on a dataset:

  - `meta(path)`: the dataset description (size, frames, geometry, overload level),
  - `image(path, frame, count)`: the packed sum, `{"data", "shape"}`,
  - `warm(path, frame, count)`: prepare a sum ahead,
  - `roi(path, frame, count, x, y, w, h)`: float32 pixels of an area, `{"data", "shape", "origin"}`,
  - `histogram(path, frame, count)`: `{"edges", "counts", "p": {"p50", "p90", "p99", "p999"}, "max"}`,
  - `spots(path, frame, count)`: up to 500 `{"x", "y", "counts", "snr"}`, strongest first,
  - `data_file_range(data_file)`: the first and last frame a data file holds.

  It raises `dataviewer.pool.WorkerError` with the worker's exception message.

- `resolve(path, extra_roots=())`: the real path, or `PermissionError`.

- `datasets(directory, depth=3)`: the master files under a directory, newest first.

- `announce(master, data_file)`: announce a written data file (`liveFrame`).

- `last_live`: the last announcement, or `None`.

Signal:

- `liveFrame (dict)`: `{master, data_file, first, last}`, see
  {ref}`data-viewer-live`.

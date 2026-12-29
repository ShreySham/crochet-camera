"""Open the Crochet Camera locally and let its workpiece meter control the Kiyo Pro shutter."""
import argparse
import ctypes as ct
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import subprocess
from time import monotonic, sleep
from urllib.parse import urlsplit
import uuid
import webbrowser


PAGE = Path(__file__).with_name('Crochet Camera.html')
EXPOSURE = 4
WHITE_BALANCE = 7
AUTOMATIC = 1
MANUAL = 2
Pointer = ct.c_void_p
Long = ct.c_long
PointerOut = ct.POINTER(Pointer)
LongOut = ct.POINTER(Long)
ref = ct.byref


class Guid(ct.Structure):
    _fields_ = [('value', ct.c_ubyte * 16)]

    def __init__(self, value):
        super().__init__((ct.c_ubyte * 16).from_buffer_copy(uuid.UUID(value).bytes_le))


GuidIn = ct.POINTER(Guid)


def invoke(interface, index, signature, *args):
    vtable = ct.cast(interface, ct.POINTER(ct.POINTER(Pointer)))[0]
    method = ct.WINFUNCTYPE(Long, Pointer, *signature)(vtable[index])
    return method(interface, *args)


def check(result):
    if result != 0:
        raise OSError(f'Camera driver returned 0x{result & 0xffffffff:08x}')


def query_controls():
    """Find the Kiyo Pro by its USB IDs and open IAMCameraControl and IAMVideoProcAmp."""
    ole = ct.OleDLL('ole32')
    system, devices, bind, source, control = (Pointer() for _ in range(5))
    ole.CoCreateInstance(ref(Guid('62be5d10-60eb-11d0-bd3b-00a0c911ce86')), None, 1,
                         ref(Guid('29840822-5b84-11d0-bd3b-00a0c911ce86')), ref(system))
    try:
        check(invoke(system, 3, (GuidIn, PointerOut, Long),
                     ref(Guid('860bb310-5d01-11d0-bd3b-00a0c911ce86')), ref(devices), 0))
        ole.CreateBindCtx(0, ref(bind))
        moniker = Pointer()
        while invoke(devices, 3, (Long, PointerOut, Pointer), 1, ref(moniker), None) == 0:
            try:
                name = Pointer()
                check(invoke(moniker, 20, (Pointer, Pointer, PointerOut), bind, None, ref(name)))
                path = ct.wstring_at(name).lower()
                ole.CoTaskMemFree(name)
                if 'vid_1532&pid_0e05&mi_00' not in path:
                    continue
                check(invoke(moniker, 8, (Pointer, Pointer, GuidIn, PointerOut), bind, None,
                             ref(Guid('56a86895-0ad4-11ce-b03a-0020af0ba770')), ref(source)))
                check(invoke(source, 0, (GuidIn, PointerOut),
                             ref(Guid('c6e13370-30ac-11d0-a18c-00a0c9118956')), ref(control)))
                # Backlight compensation can wash out the desk under the work lamp.
                processing = Pointer()
                if invoke(source, 0, (GuidIn, PointerOut),
                          ref(Guid('c6e13360-30ac-11d0-a18c-00a0c9118956')), ref(processing)) == 0:
                    backlight, flags = Long(), Long()
                    if (invoke(processing, 5, (Long, LongOut, LongOut), 8, ref(backlight), ref(flags)) == 0
                            and backlight.value):
                        invoke(processing, 4, (Long, Long, Long), 8, 0, MANUAL)
                return control, processing
            finally:
                invoke(moniker, 2, ())
        raise OSError('Razer Kiyo Pro was not found.')
    finally:
        for interface in (source, bind, devices, system):
            if interface:
                invoke(interface, 2, ())


class WorkpieceExposure:
    def __init__(self):
        self.control = None
        self.processing = None
        self.original = None
        self.original_white = None
        self.white = None
        self.value = None
        self.last_seen = 0
        self.next_adjustment = 0
        self.direction = 0
        self.consecutive = 0
        self.held = None
        self.last_step = 0
        self.failing = None

    def get(self):
        value, flags = Long(), Long()
        check(invoke(self.control, 5, (Long, LongOut, LongOut), EXPOSURE, ref(value), ref(flags)))
        return value.value, flags.value

    def set(self, value, mode):
        check(invoke(self.control, 4, (Long, Long, Long), EXPOSURE, value, mode))
        self.value, actual_mode = self.get()
        if not actual_mode & mode:
            raise OSError('The Kiyo Pro did not accept the exposure mode.')

    def get_white(self):
        value, flags = Long(), Long()
        check(invoke(self.processing, 5, (Long, LongOut, LongOut), WHITE_BALANCE, ref(value), ref(flags)))
        return value.value, flags.value

    def set_white(self, value, mode):
        check(invoke(self.processing, 4, (Long, Long, Long), WHITE_BALANCE, value, mode))

    def connect_white(self):
        if not self.processing:
            return
        limits = [Long() for _ in range(5)]
        if invoke(self.processing, 3, (Long, LongOut, LongOut, LongOut, LongOut, LongOut),
                  WHITE_BALANCE, *(ref(value) for value in limits)) != 0:
            return
        self.white_min, self.white_max, self.white_step, _, modes = (entry.value for entry in limits)
        if modes & MANUAL and self.white_step > 0:
            self.original_white = self.get_white()

    def lock_white(self, kelvin):
        # Automatic white balance recolors the picture after every shutter step.
        if not self.original_white:
            return
        kelvin = max(self.white_min, min(self.white_max, kelvin))
        kelvin = self.white_min + (kelvin - self.white_min) // self.white_step * self.white_step
        self.white = kelvin
        if self.get_white() != (kelvin, MANUAL):
            self.set_white(kelvin, MANUAL)

    def connect(self):
        self.control, self.processing = query_controls()
        limits = [Long() for _ in range(5)]
        check(invoke(self.control, 3, (Long, LongOut, LongOut, LongOut, LongOut, LongOut),
                     EXPOSURE, *(ref(value) for value in limits)))
        minimum, maximum, step, _, modes = (entry.value for entry in limits)
        if not modes & MANUAL or step < 1:
            raise OSError('The camera driver does not expose manual shutter control.')
        self.minimum = minimum
        self.maximum = min(maximum, -7)
        self.step = step
        self.connect_white()
        self.original = self.get()
        self.value = self.original[0]
        # Start at the camera's current exposure. Camera Auto can be restored on exit.
        self.set(max(self.minimum, min(self.maximum, self.original[0])), MANUAL)
        self.next_adjustment = monotonic() + .375

    def release(self):
        self.held = None
        self.last_step = 0

    def meter(self, *args):
        """Update, riding out the brief errors the Kiyo Pro returns while it is busy."""
        try:
            self.update(*args)
            self.failing = None
        except OSError:
            if self.original is None:
                raise
            if self.failing is None:
                self.failing = monotonic()
            if monotonic() - self.failing > 3:
                raise
        return self.value

    @staticmethod
    def retry(read):
        for _ in range(6):
            try:
                return read()
            except OSError:
                sleep(.15)
        return read()

    def update(self, reading, kelvin, hold=False, tracked=False):
        """Meter the workpiece. With hold, keep the shutter once a tracked target has settled."""
        self.last_seen = monotonic()
        if not hold:
            self.release()
        if not self.control:
            self.connect()
        else:
            current, mode = self.get()
            wanted = self.value if self.held is None else self.held
            if current != wanted or mode != MANUAL:
                adopted = current if self.held is None else self.held
                self.set(max(self.minimum, min(self.maximum, adopted)), MANUAL)
                self.consecutive = 0
        self.lock_white(kelvin)
        if self.held is not None or reading is None or self.last_seen < self.next_adjustment:
            return self.value
        peak, clipped = reading
        direction = -1 if peak > 246 or clipped > .045 else 1 if peak < 165 else 0
        self.consecutive = self.consecutive + 1 if direction == self.direction else 1
        self.direction = direction
        if not tracked:
            self.last_step = 0
        settling = hold and tracked
        threshold = 3 if direction < 0 else 7
        if settling and not direction and self.consecutive >= 8:
            self.held = self.value
        elif direction and self.consecutive >= threshold:
            proposed = max(self.minimum, min(self.maximum, self.value + direction * self.step))
            # Stop at a limit, or on the darker side when no whole stop fits between the thresholds.
            if settling and (proposed == self.value or direction > 0 > self.last_step):
                self.held = self.value
            elif proposed != self.value:
                self.set(proposed, MANUAL)
                self.last_step = direction
            self.next_adjustment = self.last_seen + .65
            self.consecutive = 0
        return self.value

    def restore(self):
        if not self.control:
            return
        try:
            pending = []
            if self.original and self.retry(self.get) == (self.value, MANUAL):
                value, flags = self.original
                target = (0, AUTOMATIC) if flags & AUTOMATIC else (value, MANUAL)
                pending.append((self.control, EXPOSURE, self.get, target))
            if self.original_white and self.retry(self.get_white) == (self.white, MANUAL):
                pending.append((self.processing, WHITE_BALANCE, self.get_white, self.original_white))
            # The Kiyo Pro can lose either of two quick writes, so recheck both until they hold.
            for _ in range(8):
                missed = [entry for entry in pending if not self.retry(lambda: self.holds(entry))]
                if not missed:
                    break
                for interface, setting, _, (value, mode) in missed:
                    invoke(interface, 4, (Long, Long, Long), setting, value, mode)
                    sleep(.15)
            else:
                raise OSError('The Kiyo Pro did not restore its automatic settings.')
        finally:
            if self.processing:
                invoke(self.processing, 2, ())
            invoke(self.control, 2, ())
            self.control = None
            self.processing = None
            self.original = None
            self.original_white = None
            self.white = None
            self.direction = 0
            self.consecutive = 0
            self.failing = None
            self.release()

    @staticmethod
    def holds(entry):
        _, _, read, (value, mode) = entry
        current, flags = read()
        return bool(flags & mode) and (mode == AUTOMATIC or current == value)


class Server(HTTPServer):
    # On Windows, address reuse would let two copies share a port and split its requests.
    allow_reuse_address = False


class Controller(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def setup(self):
        self.request.settimeout(2)
        super().setup()

    def reply(self, status, content, mime):
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(content)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        if self.headers.get('Host') != self.server.address or urlsplit(self.path).path not in ('/', '/Crochet%20Camera.html'):
            self.send_error(404)
            return
        self.reply(200, PAGE.read_bytes(), 'text/html; charset=utf-8')

    def do_POST(self):
        if (self.path != '/exposure' or self.headers.get('Host') != self.server.address or
                self.headers.get('Origin') != self.server.origin or self.headers.get('Content-Type') != 'application/json'):
            self.send_error(403)
            return
        exposure = self.server.exposure
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size < 256:
                raise ValueError('Invalid exposure reading.')
            data = json.loads(self.rfile.read(size))
            if data['action'] == 'restore':
                exposure.restore()
                result = {'restored': True}
            elif data['action'] == 'meter':
                reading = data['reading']
                if reading is not None and not (0 <= reading[0] <= 255 and 0 <= reading[1] <= 1):
                    raise ValueError('Invalid exposure reading.')
                kelvin = data['white']
                if type(kelvin) is not int:
                    raise ValueError('Invalid white balance.')
                shutter = exposure.meter(reading, kelvin, data.get('hold') is True, data.get('tracked') is True)
                result = {'shutter': shutter, 'held': exposure.held is not None}
            elif data['action'] == 'release':
                exposure.release()
                result = {'held': False}
            else:
                raise ValueError('Unknown exposure action.')
            self.reply(200, json.dumps(result).encode(), 'application/json')
        except (ValueError, KeyError, IndexError, TypeError):
            self.send_error(400)
        except OSError as error:
            try:
                exposure.restore()
            except OSError:
                pass
            self.reply(503, json.dumps({'error': str(error)}).encode(), 'application/json')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--no-browser', action='store_true')
    options = parser.parse_args()
    try:
        server = Server(('127.0.0.1', options.port), Controller)
    except OSError as error:
        raise SystemExit(f'Port {options.port} is unavailable. Close any other Crochet Camera window first. ({error})')
    server.address = f'127.0.0.1:{options.port}'
    server.origin = f'http://{server.address}'
    ole = ct.OleDLL('ole32')
    ole.CoInitialize(None)
    exposure = WorkpieceExposure()
    try:
        with server:
            server.timeout = .5
            server.exposure = exposure
            print(f'Crochet Camera is running at {server.origin}. Keep this window open while using it.', flush=True)
            if not options.no_browser:
                edge = Path(r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe')
                if edge.is_file():
                    subprocess.Popen([str(edge), '--new-window', server.origin + '/'])
                else:
                    webbrowser.open(server.origin + '/')
            while True:
                server.handle_request()
                if exposure.control and monotonic() - exposure.last_seen > 8:
                    try:
                        exposure.restore()
                    except OSError as error:
                        print(f'Camera exposure could not be restored: {error}', flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            exposure.restore()
        finally:
            ole.CoUninitialize()


if __name__ == '__main__':
    main()

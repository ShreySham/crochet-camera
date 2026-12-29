"""Open the Crochet Camera locally and let its workpiece meter control the Kiyo Pro shutter."""
import ctypes as ct
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import subprocess
import sys
from time import monotonic
from urllib.parse import urlsplit
import uuid
import webbrowser


ADDRESS = '127.0.0.1:8765'
ORIGIN = f'http://{ADDRESS}'
PAGE = Path(__file__).with_name('Crochet Camera.html')
EXPOSURE = 4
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


def query_exposure():
    """Find the Kiyo Pro by its USB IDs and open IAMCameraControl."""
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
                    try:
                        backlight, flags = Long(), Long()
                        if (invoke(processing, 5, (Long, LongOut, LongOut), 8, ref(backlight), ref(flags)) == 0
                                and backlight.value):
                            invoke(processing, 4, (Long, Long, Long), 8, 0, MANUAL)
                    finally:
                        invoke(processing, 2, ())
                return control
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
        self.original = None
        self.value = None
        self.last_seen = 0
        self.next_adjustment = 0
        self.direction = 0
        self.consecutive = 0

    def get(self):
        value, flags = Long(), Long()
        check(invoke(self.control, 5, (Long, LongOut, LongOut), EXPOSURE, ref(value), ref(flags)))
        return value.value, flags.value

    def set(self, value, mode):
        check(invoke(self.control, 4, (Long, Long, Long), EXPOSURE, value, mode))
        self.value, actual_mode = self.get()
        if not actual_mode & mode:
            raise OSError('The Kiyo Pro did not accept the exposure mode.')

    def connect(self):
        self.control = query_exposure()
        limits = [Long() for _ in range(5)]
        check(invoke(self.control, 3, (Long, LongOut, LongOut, LongOut, LongOut, LongOut),
                     EXPOSURE, *(ref(value) for value in limits)))
        minimum, maximum, step, _, modes = (entry.value for entry in limits)
        if not modes & MANUAL or step < 1:
            raise OSError('The camera driver does not expose manual shutter control.')
        self.minimum = minimum
        self.maximum = min(maximum, -7)
        self.step = step
        self.original = self.get()
        # Start at the camera's current exposure. Camera Auto can be restored on exit.
        self.set(max(self.minimum, min(self.maximum, self.original[0])), MANUAL)
        self.next_adjustment = monotonic() + .375

    def update(self, reading):
        self.last_seen = monotonic()
        if not self.control:
            self.connect()
        else:
            current, mode = self.get()
            if current != self.value or mode != MANUAL:
                self.set(max(self.minimum, min(self.maximum, current)), MANUAL)
                self.consecutive = 0
        if reading is None or self.last_seen < self.next_adjustment:
            return self.value
        peak, clipped = reading
        direction = -1 if peak > 246 or clipped > .045 else 1 if peak < 165 else 0
        self.consecutive = self.consecutive + 1 if direction == self.direction else 1
        self.direction = direction
        threshold = 3 if direction < 0 else 7
        if direction and self.consecutive >= threshold:
            proposed = max(self.minimum, min(self.maximum, self.value + direction * self.step))
            if proposed != self.value:
                self.set(proposed, MANUAL)
            self.next_adjustment = self.last_seen + .65
            self.consecutive = 0
        return self.value

    def restore(self):
        if not self.control:
            return
        try:
            if self.original and self.get() == (self.value, MANUAL):
                value, flags = self.original
                self.set(0 if flags & AUTOMATIC else value, AUTOMATIC if flags & AUTOMATIC else MANUAL)
        finally:
            invoke(self.control, 2, ())
            self.control = None
            self.original = None
            self.direction = 0
            self.consecutive = 0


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
        if self.headers.get('Host') != ADDRESS or urlsplit(self.path).path not in ('/', '/Crochet%20Camera.html'):
            self.send_error(404)
            return
        self.reply(200, PAGE.read_bytes(), 'text/html; charset=utf-8')

    def do_POST(self):
        if (self.path != '/exposure' or self.headers.get('Host') != ADDRESS or
                self.headers.get('Origin') != ORIGIN or self.headers.get('Content-Type') != 'application/json'):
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
                result = {'shutter': exposure.update(reading)}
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
    ole = ct.OleDLL('ole32')
    ole.CoInitialize(None)
    exposure = WorkpieceExposure()
    try:
        with HTTPServer(('127.0.0.1', 8765), Controller) as server:
            server.timeout = .5
            server.exposure = exposure
            print(f'Crochet Camera is running at {ORIGIN}. Keep this window open while using it.', flush=True)
            if '--no-browser' not in sys.argv:
                edge = Path(r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe')
                if edge.is_file():
                    subprocess.Popen([str(edge), '--new-window', ORIGIN + '/'])
                else:
                    webbrowser.open(ORIGIN + '/')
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

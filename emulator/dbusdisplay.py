"""A client of QEMU's D-Bus display that follows a display: on a host where
QEMU's VNC server is slow, the launcher's window gets a VM's display with it.

QEMU's VNC server looks at the display every 30 ms and waits longer after each
look that found nothing new; a display that changed 35 times a second reached
a client 15 to 20 times a second, whatever the client asked for. Over D-Bus
(QEMU's "-display dbus,p2p=yes") QEMU sends each picture when the target shows
it. Nothing of D-Bus has to be installed: the connection is a private socket
pair that QEMU is handed over its machine protocol, and this module speaks
the little of the D-Bus wire format that the display needs.

    client = Client(qmp_path, on_size, on_update, on_state)
    client.start()          # a thread; it connects, and connects again
    ...
    client.close()

The interface is that of emulator/rfb.py's Client, so that a viewer takes
either: `qmp_path` is the socket of a QEMU machine protocol server kept for
this client, the callbacks run on the client's thread, and after on_update the
client waits for `shown()` before it hands over the next picture. QEMU does
not wait: pictures that arrive while the viewer draws are taken in, and the
viewer gets the newest when it is done.

A display that the host's GPU renders (QEMU's "-display dbus,p2p=yes,gl=on",
on Linux) comes as the GPU's own buffer and not as pixels: QEMU sends a file
descriptor of it (ScanoutDMABUF), and then says for each picture that the
buffer has changed (UpdateDMABUF). A client with `on_buffer` gets those:
on_buffer(buffer) with the descriptor, which is then the viewer's to close,
and on_update(x, y, width, height, None) for each picture. QEMU holds the
target's drawing until an UpdateDMABUF is answered, so the client answers
when the viewer has drawn (`shown()`), or after BUFFER_WAIT seconds.

On Windows the connection is made another way and the pictures come another
way. Python has no Unix sockets there, though Windows has them, and QEMU
finds out who its listener is only over one (it asks the socket for the
peer's process); so the pair is made with Windows' own calls. QEMU is given
its end as a duplicate made for its process (get-win32-socket over the machine
protocol, which is a port of the loopback address there, and RegisterListener
with the duplicate's description), which is why `address` then names the file
with QEMU's process id as well: "HOST:PORT|FILE". A listener that says it has
the interface Win32.Map gets no pixels in the messages: QEMU hands over a
handle to the memory the display is in (ScanoutMap) and then says what changed
(UpdateMap), and this client copies a picture out of it when the viewer is
ready for one. A display that the host's GPU renders ("-display
dbus,p2p=yes,gl=es") comes as a texture of Direct3D 11 that QEMU shares
(ScanoutTexture2d, UpdateTexture2d, for a listener with the interface
Win32.D3d11): QEMU's OpenGL ES is ANGLE on Direct3D there, and QEMU 11.1.0
then calls a listener without that interface all the same, fails, and holds
the target's drawing for good. This client copies the texture on the GPU when
QEMU says it changed, answers, and reads the copy back when the viewer is
ready for a picture.
"""
import array
import base64
import collections
import ctypes
import json
import os
import socket
import struct
import tempfile
import threading
import time
import uuid

CONSOLE = b"/org/qemu/Display1/Console_0"
# Pixman's names for four bytes a pixel as blue, green, red, unused or alpha
# (on a little-endian host), which is what the viewer draws.
PIXEL_FORMATS = (0x20020888, 0x20028888)
METHOD_CALL, METHOD_RETURN, ERROR = 1, 2, 3
NO_REPLY_EXPECTED = 1
# Header fields: path, interface, member, error name, reply serial, signature, file descriptors.
PATH, INTERFACE, MEMBER, ERROR_NAME, REPLY_SERIAL, SIGNATURE, UNIX_FDS = 1, 2, 3, 4, 5, 8, 9
# What QEMU's end of the picture socket may hold unsent. A socket of this kind
# takes 8 KB at a time on macOS unless told otherwise.
SEND_BUFFER = 8 << 20
# How long the target's drawing is held for a viewer that does not draw (a
# window that is hidden draws nothing).
BUFFER_WAIT = 0.1
# A buffer whose layout the GPU driver has not named (DRM_FORMAT_MOD_INVALID).
NO_MODIFIER = 0x00ffffffffffffff
WINDOWS = os.name == "nt"


class Closed(Exception):
    """QEMU ended the connection, refused it, or the client was closed."""


def _pad(length, alignment):
    return (-length) % alignment


def _field(code, signature, value):
    out = bytes([code, len(signature)]) + signature + b"\0"
    if signature in (b"s", b"o"):
        out += b"\0" * _pad(len(out), 4) + struct.pack("<I", len(value)) + value + b"\0"
    elif signature == b"g":
        out += bytes([len(value)]) + value + b"\0"
    else:                                                   # b"u"
        out += b"\0" * _pad(len(out), 4) + struct.pack("<I", value)
    return out


def _message(kind, serial, fields, body=b"", flags=0):
    array = b""
    for field in fields:
        array += b"\0" * _pad(len(array), 8) + field
    head = struct.pack("<cBBBIII", b"l", kind, flags, 1, len(body), serial, len(array)) + array
    return head + b"\0" * _pad(len(head), 8) + body


def _receive(connection, count, into=None):
    data = bytearray(count) if into is None else into
    view = memoryview(data)
    got = 0
    while got < count:
        read = connection.recv_into(view[got:count], count - got)
        if not read:
            raise Closed()
        got += read
    return data


def _header(connection):
    """The next message's (kind, flags, serial, fields, body length); its body
    is still to be read."""
    endian, kind, flags, _, body, serial, fields_length = struct.unpack("<cBBBIII", bytes(_receive(connection, 16)))
    if endian != b"l":
        raise Closed()
    array = bytes(_receive(connection, fields_length + _pad(16 + fields_length, 8)))[:fields_length]
    fields = {}
    at = 0
    while at < fields_length:
        at += _pad(at, 8)
        code, length = array[at], array[at + 1]
        signature = array[at + 2:at + 2 + length]
        at += 3 + length
        if signature in (b"s", b"o"):
            at += _pad(at, 4)
            size = struct.unpack_from("<I", array, at)[0]
            fields[code] = array[at + 4:at + 4 + size]
            at += 5 + size
        elif signature == b"g":
            size = array[at]
            fields[code] = array[at + 1:at + 1 + size]
            at += 2 + size
        elif signature == b"u":
            at += _pad(at, 4)
            fields[code] = struct.unpack_from("<I", array, at)[0]
            at += 4
        else:
            raise Closed()
    return kind, flags, serial, fields, body


# The listener's second way to get a GPU buffer (QEMU 10.1 and later), which
# takes one of several planes: QEMU uses it for a listener that says it has it,
# and otherwise drops a buffer of more than one plane without a word. Some
# drivers (Intel's) lay a display out in more than one.
LISTENER_INTERFACE = b"org.qemu.Display1.Listener"
PLANES_INTERFACE = b"org.qemu.Display1.Listener.Unix.ScanoutDMABUF2"
SIGNATURE = 8


# The listener's ways to get the display on Windows: as memory that QEMU shares with it, and
# as a texture of Direct3D 11 that QEMU shares with it.
WINDOWS_INTERFACES = (b"org.qemu.Display1.Listener.Win32.Map", b"org.qemu.Display1.Listener.Win32.D3d11")


def _properties(interface, optional):
    """The answer to "GetAll" for one of the listener's interfaces, as a
    D-Bus a{sv}: "Interfaces" with the optional ones this listener has."""
    entries = b""
    if interface == LISTENER_INTERFACE:
        key = b"Interfaces"
        entries = struct.pack("<I", len(key)) + key + b"\0" + b"\x02as\0"
        entries += b"\0" * _pad(8 + len(entries), 4)
        names = b""
        for name in optional:
            names += b"\0" * _pad(len(names), 4) + struct.pack("<I", len(name)) + name + b"\0"
        entries += struct.pack("<I", len(names)) + names
    return struct.pack("<I", len(entries)) + b"\0" * 4 + entries


def _planes(body, descriptors):
    """A ScanoutDMABUF2 message's body as a buffer for the viewer; None if it
    is not what QEMU's interface says."""
    at = 0

    def numbers(count):
        nonlocal at
        at += _pad(at, 4)
        found = struct.unpack_from("<%dI" % count, body, at)
        at += 4 * count
        return found

    def listed():
        return numbers(numbers(1)[0] // 4)
    try:
        handles = listed()
        _, _, width, height = numbers(4)        # the place in the buffer is its start in all QEMU sends
        offsets, strides = listed(), listed()
        count, fourcc, _, _ = numbers(4)
        at += _pad(at, 8)
        modifier = struct.unpack_from("<Q", body, at)[0]
        at += 8
        y0_top = numbers(1)[0]
    except struct.error:
        return None
    if not 1 <= count <= 4 or len(offsets) < count or len(strides) < count or not handles \
            or max(handles) >= len(descriptors):
        return None
    # A plane without a descriptor of its own is in the buffer of the one before.
    planes = [(descriptors[handles[min(plane, len(handles) - 1)]], offsets[plane], strides[plane])
              for plane in range(count)]
    return {"descriptor": planes[0][0], "width": width, "height": height, "stride": planes[0][2],
            "format": fourcc, "modifier": modifier, "top_first": not y0_top, "planes": planes,
            "descriptors": list(descriptors), "message": "ScanoutDMABUF2"}


class _WithDescriptors:
    """A socket whose reads keep the file descriptors that come with the
    bytes, in `descriptors`, in the order they came."""

    def __init__(self, connection):
        self._connection = connection
        self.descriptors = collections.deque()

    def recv_into(self, view, count):
        read, ancillary, _, _ = self._connection.recvmsg_into([view[:count]], socket.CMSG_SPACE(16 * 4))
        for level, kind, data in ancillary:
            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                found = array.array("i")
                found.frombytes(data[:len(data) - len(data) % found.itemsize])
                self.descriptors.extend(found)
        return read

    def recv(self, count):
        data = bytearray(count)
        return bytes(data[:self.recv_into(memoryview(data), count)])

    def discard(self):
        while self.descriptors:
            try:
                os.close(self.descriptors.popleft())
            except OSError:
                pass

    def __getattr__(self, name):
        return getattr(self._connection, name)


def _authenticate(connection):
    """D-Bus's opening lines, as the user this program runs as."""
    def line():
        text = b""
        while not text.endswith(b"\r\n"):
            byte = connection.recv(1)
            if not byte:
                raise Closed()
            text += byte
        return text
    # The user is named by number, and on Windows by the security identifier's text.
    user = _windows_user() if WINDOWS else str(os.getuid())
    connection.sendall(b"\0AUTH EXTERNAL " + user.encode().hex().encode() + b"\r\n")
    answer = line()
    if WINDOWS and not answer.startswith(b"OK"):
        # GLib before 2.92 has no way on Windows to compare the identifier with the socket's
        # other end, so its server turns every EXTERNAL login down (QEMU 11.1.0 from winget has
        # GLib 2.88.3), and QEMU allows a client without a name on Windows for that reason. A
        # QEMU with a later GLib takes the identifier, which is why it is tried first.
        # (docs/frame-transfer.md, "Run on the Windows host".) So QEMU takes a client
        # without a name. The socket is one of a pair that only this program and QEMU hold.
        connection.sendall(b"AUTH ANONYMOUS\r\n")
        answer = line()
    if not answer.startswith(b"OK"):
        raise Closed()
    connection.sendall(b"NEGOTIATE_UNIX_FD\r\n")
    line()
    connection.sendall(b"BEGIN\r\n")


def _windows_user():
    """The security identifier of the user this program runs as, as text."""
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    advapi.OpenProcessToken.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)]
    advapi.GetTokenInformation.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32,
                                           ctypes.POINTER(ctypes.c_uint32)]
    advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    token = ctypes.c_void_p()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):   # TOKEN_QUERY
        raise Closed()
    try:
        size = ctypes.c_uint32()
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))                       # TokenUser
        held = ctypes.create_string_buffer(size.value)
        if not advapi.GetTokenInformation(token, 1, held, size, ctypes.byref(size)):
            raise Closed()
        text = ctypes.c_void_p()
        # The information starts with the address of the identifier.
        if not advapi.ConvertSidToStringSidW(ctypes.cast(held, ctypes.POINTER(ctypes.c_void_p))[0],
                                             ctypes.byref(text)):
            raise Closed()
        try:
            return ctypes.wstring_at(text.value)
        finally:
            kernel.LocalFree(text)
    finally:
        kernel.CloseHandle(token)


class _SocketAddress(ctypes.Structure):
    _fields_ = [("family", ctypes.c_ushort), ("path", ctypes.c_char * 108)]


def _windows_pair():
    """Two connected Unix sockets on Windows, which has no call for a pair:
    one listens at a path in a directory of its own, the other connects."""
    winsock = ctypes.WinDLL("ws2_32", use_last_error=True)
    winsock.socket.restype = winsock.accept.restype = ctypes.c_size_t
    winsock.socket.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
    winsock.bind.argtypes = winsock.connect.argtypes = [ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int]
    winsock.listen.argtypes = [ctypes.c_size_t, ctypes.c_int]
    winsock.accept.argtypes = [ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
    winsock.closesocket.argtypes = [ctypes.c_size_t]
    none = ctypes.c_size_t(-1).value
    # The directory for temporary files, or one of the launcher's: a program that Windows runs
    # as a packaged application binds a socket under the user's AppData without an error, and
    # the socket is not there afterwards.
    problem = "no directory for a Unix socket"
    for parent in (tempfile.gettempdir(), os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                       "build", "run")):
        directory = os.path.join(parent, "emu-%s" % os.urandom(6).hex())
        path = os.path.join(directory, "s")
        if len(path.encode("utf-8")) >= 108 or not os.path.isdir(parent):
            continue
        os.mkdir(directory)
        made = []
        try:
            address = _SocketAddress(1, path.encode("utf-8"))           # AF_UNIX
            listener = winsock.socket(1, socket.SOCK_STREAM, 0)
            if listener == none:
                raise OSError("Windows made no Unix socket (error %d)" % ctypes.get_last_error())
            made.append(listener)
            if winsock.bind(listener, ctypes.byref(address), ctypes.sizeof(address)) or winsock.listen(listener, 1):
                raise OSError("no Unix socket at %s (error %d)" % (path, ctypes.get_last_error()))
            if not os.path.exists(path):
                problem = "a Unix socket bound at %s is not there" % path
                continue
            first = winsock.socket(1, socket.SOCK_STREAM, 0)
            if first == none:
                raise OSError("Windows made no Unix socket (error %d)" % ctypes.get_last_error())
            made.append(first)
            if winsock.connect(first, ctypes.byref(address), ctypes.sizeof(address)):
                raise OSError("no connection to %s (error %d)" % (path, ctypes.get_last_error()))
            second = winsock.accept(listener, None, None)
            if second == none:
                raise OSError("no connection at %s (error %d)" % (path, ctypes.get_last_error()))
            made.append(second)
            # Python's socket objects take them with the family named: it knows none of this kind.
            pair = [socket.socket(1, socket.SOCK_STREAM, 0, fileno=handle) for handle in (first, second)]
            made = [listener]
            return pair
        finally:
            for handle in made:
                winsock.closesocket(handle)
            for remove, what in ((os.unlink, path), (os.rmdir, directory)):
                try:
                    remove(what)
                except OSError:
                    pass
    raise OSError(problem)


def _windows_address(address):
    """("HOST", PORT) of QEMU's machine protocol and QEMU's process id, from
    "HOST:PORT|FILE"; the file is there once QEMU has started."""
    where, _, pid_file = address.partition("|")
    name, _, port = where.rpartition(":")
    with open(pid_file) as handle:
        return (name, int(port)), int(handle.read().split()[0])


def _hand_to_qemu(qmp_path, descriptor):
    """Give QEMU one end of a socket pair as a client of its D-Bus display.
    On Windows `descriptor` is the socket itself, and QEMU gets a duplicate."""
    if WINDOWS:
        qmp_path, pid = _windows_address(qmp_path)
        control = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    else:
        control = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        control.settimeout(10)
        control.connect(qmp_path)
        lines = control.makefile("rb")

        def command(name, arguments=None, descriptors=()):
            data = (json.dumps({"execute": name, "arguments": arguments or {}}) + "\n").encode()
            if descriptors:
                socket.send_fds(control, [data], list(descriptors))
            else:
                control.sendall(data)
            while True:
                text = lines.readline()
                if not text:
                    raise Closed()
                answer = json.loads(text)
                if "error" in answer:
                    raise Closed()
                if "return" in answer:
                    return answer

        if not lines.readline():                            # the greeting
            raise Closed()
        command("qmp_capabilities")
        if WINDOWS:
            command("get-win32-socket", {"info": base64.b64encode(descriptor.share(pid)).decode(),
                                         "fdname": "emu-display"})
        else:
            command("getfd", {"fdname": "emu-display"}, [descriptor])
        command("add_client", {"protocol": "@dbus-display", "fdname": "emu-display"})
    finally:
        control.close()


class _Mapped:
    """The memory QEMU shares a display in on Windows, by the handle QEMU made
    for this process."""

    def __init__(self, handle, offset, width, height, stride):
        self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel.MapViewOfFile.restype = ctypes.c_void_p
        self._kernel.MapViewOfFile.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                                               ctypes.c_size_t]
        self._kernel.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
        self._kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        self._handle = handle
        self.offset, self.width, self.height, self.stride = offset, width, height, stride
        length = offset + stride * (height - 1) + width * 4
        self._at = self._kernel.MapViewOfFile(handle, 0x0004, 0, 0, length)        # FILE_MAP_READ
        if not self._at:
            self._kernel.CloseHandle(handle)
            raise OSError("the display's memory could not be mapped (error %d)" % ctypes.get_last_error())
        self._view = memoryview((ctypes.c_ubyte * length).from_address(self._at)).cast("B")

    def picture(self):
        """The display as it is now, four bytes a pixel without gaps between the rows."""
        row = self.width * 4
        if self.stride == row:
            return bytearray(self._view[self.offset:self.offset + row * self.height])
        frame = bytearray(row * self.height)
        target = memoryview(frame)
        for line in range(self.height):
            start = self.offset + line * self.stride
            target[line * row:(line + 1) * row] = self._view[start:start + row]
        return frame

    def close(self):
        self._view.release()
        self._view = None
        self._kernel.UnmapViewOfFile(self._at)
        self._kernel.CloseHandle(self._handle)


def _com(pointer, index, result, *arguments):
    """The method at `index` of a COM object, to be called with the object first."""
    table = ctypes.cast(ctypes.cast(pointer, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
    return ctypes.WINFUNCTYPE(result, ctypes.c_void_p, *arguments)(table[index])


def _interface(pointer, identifier):
    """Another interface of a COM object, or None."""
    found = ctypes.c_void_p()
    status = _com(pointer, 0, ctypes.c_long, ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p))(
        pointer, uuid.UUID(identifier).bytes_le, ctypes.byref(found))
    return found if status == 0 and found else None


def _release(pointer):
    if pointer:
        _com(pointer, 2, ctypes.c_ulong)(pointer)


class _Texture:
    """The textures of Direct3D 11 that QEMU shares a display in on Windows,
    one after another: the target shows its pictures from two or more in
    turn. `show()` takes the next by the handle QEMU made for this process,
    `copy()` copies it on the GPU into a texture of this program's, and
    `picture()` reads that one. The numbers are the places of the methods in
    Direct3D 11's interfaces (d3d11.h, d3d11_1.h, dxgi.h)."""
    RGBA, BGRA = (28, 29), (87, 88, 91, 93)         # DXGI formats of four bytes a pixel

    def __init__(self):
        self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        self._device = self._context = self._opener = self._shared = self._copy = self._mutex = None
        self._described = None      # the texture that _copy was made for
        self._shown = None          # (place, top row first, format) of the texture QEMU shows
        self._copied = None         # the same of what _copy holds
        direct3d = ctypes.WinDLL("d3d11")
        direct3d.D3D11CreateDevice.restype = ctypes.c_long
        direct3d.D3D11CreateDevice.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint,
            ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        device, context = ctypes.c_void_p(), ctypes.c_void_p()
        # The GPU's driver (1), and the version of the interface that Windows' headers name (7).
        status = direct3d.D3D11CreateDevice(None, 1, None, 0, None, 0, 7, ctypes.byref(device), None,
                                            ctypes.byref(context))
        if status:
            raise OSError("no Direct3D 11 device (0x%08x)" % (status & 0xffffffff))
        self._device, self._context = device, context
        self._opener = _interface(device, "a04bfb29-08ef-43d6-a49c-a9bdbdcbe686")            # ID3D11Device1
        if self._opener is None:
            self.close()
            raise OSError("this Direct3D 11 opens no texture shared by a handle")

    def show(self, handle, texture_width, texture_height, top_first, x, y, width, height):
        try:
            _release(self._mutex)
            _release(self._shared)
            self._mutex = self._shared = self._shown = None
            if x + width > texture_width or y + height > texture_height or width <= 0 or height <= 0:
                raise OSError("QEMU's texture of %dx%d does not hold a display of %dx%d at %d,%d"
                              % (texture_width, texture_height, width, height, x, y))
            shared = ctypes.c_void_p()
            status = _com(self._opener, 48, ctypes.c_long, ctypes.c_void_p, ctypes.c_char_p,
                          ctypes.POINTER(ctypes.c_void_p))(
                self._opener, handle, uuid.UUID("6f15aaf2-d208-4e89-9ab4-489535d34f9c").bytes_le,   # ID3D11Texture2D
                ctypes.byref(shared))                                                         # OpenSharedResource1
            if status:
                raise OSError("QEMU's texture could not be opened (0x%08x)" % (status & 0xffffffff))
            self._shared = shared
            # Width, height, levels, layers, format, samples (count, quality), usage, binding,
            # access by the CPU, and other flags.
            described = (ctypes.c_uint32 * 11)()
            _com(shared, 10, None, ctypes.c_void_p)(shared, described)                         # GetDesc
            if described[4] not in self.RGBA + self.BGRA:
                raise OSError("QEMU's texture has the format %d, which is not four bytes a pixel" % described[4])
            if self._described != (described[0], described[1], described[4]):
                _release(self._copy)
                self._copy = self._copied = None
                self._described = (described[0], described[1], described[4])
                described[2], described[3], described[5], described[6] = 1, 1, 1, 0
                described[7], described[8], described[9], described[10] = 3, 0, 0x20000, 0   # for the CPU to read
                copy = ctypes.c_void_p()
                status = _com(self._device, 5, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p,
                              ctypes.POINTER(ctypes.c_void_p))(self._device, described, None, ctypes.byref(copy))
                if status:
                    self._described = None
                    raise OSError("no texture to copy the display into (0x%08x)" % (status & 0xffffffff))
                self._copy = copy
            # QEMU lets go of the texture when it says that it changed, and takes it again at the answer.
            self._mutex = _interface(shared, "9d8e1289-d7b3-465f-8126-250e349af85d")          # IDXGIKeyedMutex
            self._shown = ((x, y, width, height), top_first, self._described[2])
        finally:
            self._kernel.CloseHandle(handle)

    def copy(self):
        """Copy QEMU's texture as it is now; False if QEMU did not let go of it."""
        if self._shown is None:
            return False
        if self._mutex and _com(self._mutex, 8, ctypes.c_long, ctypes.c_uint64, ctypes.c_uint32)(
                self._mutex, 0, 100):                                                         # AcquireSync
            return False
        try:
            _com(self._context, 47, None, ctypes.c_void_p, ctypes.c_void_p)(
                self._context, self._copy, self._shared)                                      # CopyResource
        finally:
            if self._mutex:
                _com(self._mutex, 9, ctypes.c_long, ctypes.c_uint64)(self._mutex, 0)          # ReleaseSync
        self._copied = self._shown
        return True

    def picture(self):
        """The copy as a display: four bytes a pixel (blue, green, red, unused), top row first."""
        (x, y, width, height), top_first, pixel_format = self._copied
        mapped = (ctypes.c_void_p * 2)()            # the address, then the bytes of a row and of the whole
        status = _com(self._context, 14, ctypes.c_long, ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_uint,
                      ctypes.c_void_p)(self._context, self._copy, 0, 1, 0, mapped)            # Map, to read
        if status:
            raise OSError("the copy of the display could not be read (0x%08x)" % (status & 0xffffffff))
        try:
            pitch = mapped[1] & 0xffffffff
            row = width * 4
            source = memoryview((ctypes.c_ubyte * (pitch * (y + height))).from_address(mapped[0])).cast("B")
            if top_first and pitch == row and x == 0:
                frame = bytearray(source[y * pitch:(y + height) * pitch])
            else:
                frame = bytearray(row * height)
                target = memoryview(frame)
                for line in range(height):
                    start = (y + (line if top_first else height - 1 - line)) * pitch + x * 4
                    target[line * row:(line + 1) * row] = source[start:start + row]
            source.release()
        finally:
            _com(self._context, 15, None, ctypes.c_void_p, ctypes.c_uint)(self._context, self._copy, 0)   # Unmap
        if pixel_format in self.RGBA:
            frame[0::4], frame[2::4] = frame[2::4], frame[0::4]
        return frame

    def close(self):
        for held in (self._mutex, self._copy, self._shared, self._opener, self._context, self._device):
            _release(held)
        self._device = self._context = self._opener = self._shared = self._copy = self._mutex = None
        self._shown = self._copied = None


class Client(threading.Thread):
    def __init__(self, address, on_size, on_update, on_state=None, on_buffer=None):
        super().__init__(daemon=True)
        self.address = address
        self.on_size = on_size
        self.on_update = on_update
        self.on_state = on_state or (lambda text: None)
        self.on_buffer = on_buffer
        self.connected = False
        self.size = None
        self.updates = 0
        self._connections = []
        self._closing = False
        self._shown = threading.Event()
        self._shown.set()
        self._frame = None          # the display as last heard of, four bytes a pixel
        self._fresh = False         # the viewer has not been given it yet
        self._given = False         # the viewer may still be drawing from it
        self._map = None            # Windows: the memory QEMU shares the display in
        self._map_fresh = False     # it has changed since a picture was last copied out of it

    def shown(self):
        """The viewer has drawn the last update; the next may be handed over."""
        self._shown.set()

    def pending(self):
        """Whether the display has changed since the picture last handed over."""
        return self._fresh or self._map_fresh

    def close(self):
        self._closing = True
        self._shown.set()
        for connection in list(self._connections):
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    # ------------------------------------------------------------------

    def run(self):
        waited = False
        while not self._closing:
            self._connections = []
            try:
                self._follow()
            except (OSError, Closed, struct.error, ValueError):
                pass
            finally:
                was_connected = self.connected
                self.connected = False
                self._unmap()
                for connection in self._connections:
                    try:
                        connection.close()
                    except OSError:
                        pass
            if not self._closing:
                if was_connected or not waited:
                    self.on_state("the target's display is off" if was_connected else "waiting for the target's display")
                    waited = True
                time.sleep(0.2)

    def _pair(self):
        ours, theirs = _windows_pair() if WINDOWS else socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self._connections.append(ours)
        return ours, theirs

    def _follow(self):
        # One connection to ask for the pictures, and a second, which QEMU
        # gets through the first, that it sends them on.
        control, for_qemu = self._pair()
        try:
            _hand_to_qemu(self.address, for_qemu if WINDOWS else for_qemu.fileno())
        finally:
            for_qemu.close()
        control.settimeout(10)
        _authenticate(control)
        pictures, for_qemu = self._pair()
        try:
            try:
                for_qemu.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUFFER)
            except OSError:
                pass
            to_console = [_field(PATH, b"o", CONSOLE), _field(INTERFACE, b"s", b"org.qemu.Display1.Console"),
                          _field(MEMBER, b"s", b"RegisterListener")]
            if WINDOWS:
                # The description of a duplicate of the socket, made for QEMU's process.
                described = for_qemu.share(_windows_address(self.address)[1])
                control.sendall(_message(METHOD_CALL, 1, to_console + [_field(SIGNATURE, b"g", b"ay")],
                                         struct.pack("<I", len(described)) + described))
            else:
                call = _message(METHOD_CALL, 1, to_console + [_field(SIGNATURE, b"g", b"h"),
                                                              _field(UNIX_FDS, b"u", 1)], struct.pack("<I", 0))
                socket.send_fds(control, [call], [for_qemu.fileno()])
        finally:
            for_qemu.close()
        kind, _, _, _, body = _header(control)
        _receive(control, body)
        if kind != METHOD_RETURN:
            raise Closed()
        pictures.settimeout(10)
        if self.on_buffer is not None and hasattr(pictures, "recvmsg_into"):
            pictures = _WithDescriptors(pictures)
        _authenticate(pictures)
        self.connected = True
        self.on_state("")
        self._shown.set()
        serial = 1
        # A short wait, so that a picture which came while the viewer drew is
        # handed over when it is done, also when no other follows.
        pictures.settimeout(0.02)
        while not self._closing:
            try:
                kind, flags, call_serial, fields, body = _header(pictures)
            except socket.timeout:
                self._hand_over()
                continue
            pictures.settimeout(10)
            answer = self._take(pictures, fields.get(MEMBER), body)
            if kind == METHOD_CALL and not flags & NO_REPLY_EXPECTED:
                serial += 1
                said = [_field(REPLY_SERIAL, b"u", call_serial)]
                if answer:
                    said.append(_field(SIGNATURE, b"g", b"a{sv}"))
                pictures.sendall(_message(METHOD_RETURN, serial, said, answer or b""))
            self._hand_over()
            pictures.settimeout(0.02)

    def _take(self, connection, member, body):
        """Read one message's body: a whole picture (Scanout), a part of one
        (Update), or something this client has no use for. Returns the body of
        the answer where that is not empty: the listener's properties."""
        answer = None
        if member == b"GetAll" and (self.on_buffer is not None or WINDOWS) and 4 <= body <= 4096:
            asked = bytes(_receive(connection, body))
            answer = _properties(asked[4:4 + struct.unpack_from("<I", asked)[0]],
                                 WINDOWS_INTERFACES if WINDOWS else (PLANES_INTERFACE,))
        elif member == b"ScanoutMap" and body >= 28 and WINDOWS:
            handle, offset, width, height, stride, pixel_format = struct.unpack(
                "<QIIIII", bytes(_receive(connection, 28)))
            _receive(connection, body - 28)
            self._unmap()
            self._frame, self._fresh = None, False
            if pixel_format in PIXEL_FORMATS and width > 0 and height > 0 and stride >= width * 4:
                self._map = _Mapped(handle, offset, width, height, stride)
                self._set_size(width, height)
                self._map_fresh = True
        elif member == b"UpdateMap" and body >= 16:
            _receive(connection, body)
            self._map_fresh = isinstance(self._map, _Mapped)
        elif member == b"ScanoutTexture2d" and body >= 36 and WINDOWS:
            handle, texture_width, texture_height, y0_top, x, y, width, height = struct.unpack(
                "<QIIIIIII", bytes(_receive(connection, 36)))
            _receive(connection, body - 36)
            if not isinstance(self._map, _Texture):
                self._unmap()
                self._map = _Texture()
            # QEMU holds the texture until it says that it changed, so nothing is copied yet.
            self._map.show(handle, texture_width, texture_height, not y0_top, x, y, width, height)
            self._set_size(width, height)
        elif member == b"UpdateTexture2d" and body >= 16:
            _receive(connection, body)
            # QEMU holds the target's drawing until this is answered; the copy is the GPU's.
            if isinstance(self._map, _Texture) and self._map.copy():
                self._map_fresh = True
        elif member == b"ScanoutDMABUF2" and body <= 4096 and getattr(connection, "descriptors", None):
            buffer = _planes(bytes(_receive(connection, body)), list(connection.descriptors))
            if buffer is not None:
                connection.descriptors.clear()      # the viewer's to close now
                self._frame, self._fresh = None, False
                self._set_size(buffer["width"], buffer["height"])
                self.on_buffer(buffer)
        elif member == b"Scanout" and body >= 20:
            width, height, stride, pixel_format, length = struct.unpack("<IIIII", bytes(_receive(connection, 20)))
            self._picture(connection, 0, 0, width, height, stride, pixel_format, length, whole=True)
            _receive(connection, body - 20 - length)
        elif member == b"ScanoutDMABUF" and body >= 36 and getattr(connection, "descriptors", None):
            # The descriptor's place among those of the message (always the
            # first), then the buffer's layout.
            _, width, height, stride, fourcc, modifier, y0_top = struct.unpack(
                "<IIIIIxxxxQI", bytes(_receive(connection, 36)))
            _receive(connection, body - 36)
            descriptor = connection.descriptors.popleft()
            self._frame, self._fresh = None, False
            self._set_size(width, height)
            self.on_buffer({"descriptor": descriptor, "width": width, "height": height, "stride": stride,
                            "format": fourcc, "modifier": modifier, "planes": [(descriptor, 0, stride)],
                            "descriptors": [descriptor],
                            # QEMU's "y0_top" is set for a buffer whose first row is the bottom one:
                            # its own windows turn the picture over when it is not set.
                            "top_first": not y0_top})
        elif member == b"UpdateDMABUF" and body >= 16:
            x, y, width, height = struct.unpack("<iiii", bytes(_receive(connection, 16)))
            _receive(connection, body - 16)
            if self.on_buffer is not None:
                self._shown.clear()
                self.updates += 1
                self.on_update(x, y, width, height, None)
                self._shown.wait(BUFFER_WAIT)
                self._shown.set()
        elif member == b"Update" and body >= 28:
            x, y, width, height, stride, pixel_format, length = struct.unpack(
                "<iiiiIII", bytes(_receive(connection, 28)))
            self._picture(connection, x, y, width, height, stride, pixel_format, length, whole=False)
            _receive(connection, body - 28 - length)
        elif body:
            _receive(connection, body)
        if hasattr(connection, "discard"):
            connection.discard()            # descriptors of a message this client has no use for
        return answer

    def _picture(self, connection, x, y, width, height, stride, pixel_format, length, whole):
        usable = pixel_format in PIXEL_FORMATS and width > 0 and height > 0 and stride >= width * 4 \
            and length >= stride * (height - 1) + width * 4
        if whole and usable and stride == width * 4:
            # Straight into a buffer of its own, which becomes the display.
            frame = bytearray(width * height * 4)
            _receive(connection, width * height * 4, frame)
            _receive(connection, length - width * height * 4)
            self._set_size(width, height)
            self._frame, self._fresh, self._given = frame, True, False
            return
        data = _receive(connection, length)
        if not usable:
            return
        if whole:
            self._set_size(width, height)
            self._frame, self._given = bytearray(width * height * 4), False
        if self._frame is None or self.size is None:
            return
        full_width, full_height = self.size
        if x < 0 or y < 0 or x + width > full_width or y + height > full_height:
            return
        if self._given:
            # The viewer may still draw from the buffer it was given.
            self._frame, self._given = bytearray(self._frame), False
        target = memoryview(self._frame)
        source = memoryview(data)
        for row in range(height):
            start = ((y + row) * full_width + x) * 4
            target[start:start + width * 4] = source[row * stride:row * stride + width * 4]
        self._fresh = True

    def _set_size(self, width, height):
        if self.size != (width, height):
            self.size = (width, height)
            self.on_size(width, height)

    def _unmap(self):
        if self._map is not None:
            self._map.close()
        self._map, self._map_fresh = None, False

    def _hand_over(self):
        if self._map_fresh and self._shown.is_set():
            # A copy, as QEMU writes the next picture into that memory while the viewer draws.
            self._frame, self._fresh, self._given, self._map_fresh = self._map.picture(), True, False, False
        if self._fresh and self._shown.is_set() and self._frame is not None and self.size is not None:
            self._shown.clear()
            self._fresh, self._given = False, True
            self.updates += 1
            self.on_update(0, 0, self.size[0], self.size[1], self._frame)

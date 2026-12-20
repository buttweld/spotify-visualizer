"""HDMI-CEC button presses using cec-ctl/PTY transport."""

import os
import pty
import queue
import re
import select
import subprocess
import time


PRESSED = re.compile(r"USER[ _-]CONTROL[ _-]PRESSED", re.I)
RELEASED = re.compile(r"USER[ _-]CONTROL[ _-]RELEASED", re.I)
RAW_PRESSED = re.compile(
    r"(?<![\w:])(?:(?:[0-9a-f]{2}|[0-9a-f]:[0-9a-f]):)?44:([0-9a-f]{2})(?![\w:])", re.I,
)
RAW_RELEASED = re.compile(r"(?<![\w:])(?:[0-9a-f]{2}|[0-9a-f]:[0-9a-f]):45(?![\w:])", re.I)
KEY_FIELD = re.compile(r"\b(?:ui[-_ ]?(?:cmd|command)|key|code)\s*[:=]\s*(.+)", re.I)
KEY_CODES = {0x00: "okay", 0x01: "up", 0x02: "down", 0x03: "left", 0x04: "right"}

KEY_CODES.update({0x20 + digit: str(digit) for digit in range(10)})
KEY_CODES.update({0x44: 'play', 0x45: 'stop', 0x46: 'pause',
                  0x48: 'rewind', 0x49: 'fast-forward'})


class PressDetector:
    """Parse named/multiline or raw events and discard held-key repeats.

    Releases only reset internal state. If a release is lost, a gap of at
    least 550 ms between pressed messages allows the next press through.
    Every repeat refreshes that timer, so a continuous hold emits once.
    """

    def __init__(self, release_timeout=0.55):
        self.release_timeout = release_timeout
        self.held_code = None
        self.last_press = float("-inf")
        self.pending = False

    def feed(self, line, now=None):
        now = time.monotonic() if now is None else now
        if RELEASED.search(line) or RAW_RELEASED.search(line):
            self.held_code = None
            self.pending = False
            return None

        raw = RAW_PRESSED.search(line)
        if PRESSED.search(line) or raw:
            self.pending = True

        if not self.pending:
            return None

        code = None
        field = KEY_FIELD.search(line)
        if raw:
            code = int(raw.group(1), 16)
        elif field:
            value = field.group(1).strip().lower()
            number = re.search(r"\b0x([0-9a-f]+)\b", value)
            if number:
                code = int(number.group(1), 16)
            elif value.isdecimal():
                code = int(value)
            else:
                names = {name: key for key, name in KEY_CODES.items()}
                names.update({"select": 0, "ok": 0, "select / ok": 0})
                code = names.get(value)
        else:
            return None  # cec-ctl may print ui-cmd on the following line.

        self.pending = False
        if code is None:
            return None
        repeated = code == self.held_code and now - self.last_press < self.release_timeout
        self.held_code = code
        self.last_press = now
        return None if repeated else KEY_CODES.get(code)


def monitor_cec(on_press, stop, device="/dev/cec0", on_event=None, commands=None):
    """Call on_press(button) for new presses until stop is set.

    Run in a worker thread; callbacks should finish quickly. Missing tools,
    devices, or monitor permissions disable CEC without stopping playback.
    """
    master_fd = slave_fd = None
    process = None
    try:
        master_fd, slave_fd = pty.openpty()
        # Monitoring alone does not claim a logical address. After a reboot
        # an unconfigured adapter can listen but the TV has no device to
        # address remote-control messages to. Register before monitoring.
        command = [
            "cec-ctl", "-d", device, "--playback", "--osd-name", "SpotifyVis",
            "--monitor",
        ]
        if on_event is not None:
            command.append("--show-raw")
        process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=slave_fd, stderr=slave_fd,
            start_new_session=True,
        )
        os.close(slave_fd)
        slave_fd = None
        print(f"CEC: registering SpotifyVis as a playback device on {device}", flush=True)
        detector = PressDetector()
        control = CECControl(device, on_event, commands) if on_event is not None else None
        buffer = b""
        last_line = "no diagnostic output"
        while not stop.is_set():
            if control is not None:
                control.tick(time.monotonic())
            ready, _, _ = select.select([master_fd], [], [], 0.2)
            if ready:
                try:
                    data = os.read(master_fd, 4096)
                except OSError:
                    break  # A closed PTY reports EIO on Linux.
                if not data:
                    break
                buffer += data
                while b"\n" in buffer:
                    raw, buffer = buffer.split(b"\n", 1)
                    line = raw.decode("utf-8", errors="replace").strip()
                    if line:
                        last_line = line
                    if re.match(r"(?:Physical Address|Logical Address Mask|Logical Addresses|OSD Name)\s*:", line):
                        print(f"CEC: {line}", flush=True)
                    if re.match(r"Logical Address Mask\s*:\s*0x0+\b", line):
                        print(
                            "CEC warning: no logical address assigned; check the HDMI "
                            "connection and TV CEC settings.", flush=True,
                        )
                    if control is not None:
                        control.feed(line)
                    button = detector.feed(line)
                    if button is not None and not stop.is_set():
                        on_press(button)
            elif process.poll() is not None:
                break
        if not stop.is_set():
            print(f"CEC disabled: cec-ctl stopped: {last_line}", flush=True)
    except OSError as exc:
        print(f"CEC disabled: {exc}", flush=True)
    finally:
        for fd in (slave_fd, master_fd):
            if fd is not None:
                os.close(fd)
        if process is not None:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


class CECEvents:
    """Decode cec-ctl raw frames and adapter addresses; ignore our transmissions."""
    def __init__(self, emit):
        self.emit = emit
        self.physical = None
        self.transmitted = False
        self.logical = set()

    def route(self, path, explicit=False):
        self.emit(('route', path))
        if explicit:
            prefix = f'{path:04x}'.rstrip('0')
            ancestor = (self.physical is not None and path != self.physical
                        and prefix and f'{self.physical:04x}'.startswith(prefix))
            if not ancestor:
                self.emit(('selection', path))

    def feed(self, line):
        address = re.search(r'(?:Physical Address|\bPA)\s*:\s*([0-9a-f])\.([0-9a-f])\.([0-9a-f])\.([0-9a-f])', line, re.I)
        if address:
            physical = int(''.join(address.groups()), 16)
            if physical not in (0, 0xffff):
                self.physical = physical
            self.emit(('physical', physical if physical not in (0, 0xffff) else None))
        mask = re.search(r'(?:Logical Address Mask|LA mask)\s*:\s*0x([0-9a-f]+)', line, re.I)
        if mask:
            self.logical = {address for address in range(15) if int(mask.group(1), 16) & (1 << address)}
        if 'Transmitted by' in line:
            self.transmitted = True
        elif 'Received from' in line:
            self.transmitted = False
        raw = re.search(r'\bRaw:\s*((?:0x[0-9a-f]{2}\s*)+)', line, re.I)
        if raw:
            frame = bytes(int(value, 16) for value in re.findall(r'0x([0-9a-f]{2})', raw.group(1), re.I))
        elif re.fullmatch(r'(?:[0-9a-f]{2}:)+[0-9a-f]{2}', line, re.I):
            frame = bytes.fromhex(line.replace(':', ''))
            self.transmitted = False
        else:
            return
        if len(frame) < 2 or self.transmitted:
            return
        sender, target = frame[0] >> 4, frame[0] & 15
        opcode = frame[1]
        if opcode == 0x90 and sender == 0 and len(frame) == 3 and frame[2] <= 3:
            self.emit(('power', frame[2]))
        elif opcode == 0x44 and sender == 0 and target in self.logical and len(frame) == 3 and frame[2] == 0x6d:
            self.emit(('source_on', None))
        elif opcode == 0x36 and sender == 0 and (target == 15 or target in self.logical):
            self.emit(('standby', None))
        elif opcode in (0x82, 0x81, 0x86) and len(frame) == 4 and target == 15:
            if opcode != 0x86 or sender == 0:
                path = int.from_bytes(frame[2:4], 'big')
                self.route(path, explicit=opcode in (0x81, 0x86) and sender == 0)
        elif opcode == 0x80 and len(frame) == 6 and target == 15:
            path = int.from_bytes(frame[4:6], 'big')
            self.route(path, explicit=sender == 0)


class CECControl:
    """Bounded CEC commands in the existing monitor worker, never the UI/audio loop."""
    def __init__(self, device, emit, commands=None):
        self.device, self.emit, self.commands = device, emit, commands
        self.tv_power = None
        self.decoder = CECEvents(self._event)
        self.next_poll = 0
        self.claim_until = 0
        self.next_claim = 0

    def _event(self, event):
        kind, value = event
        if kind == 'power':
            self.tv_power = value
        elif kind == 'source_on':
            self.tv_power = 0
        elif kind == 'standby':
            self.tv_power = 1
            self.cancel_pending()
        elif kind == 'selection' and value != self.decoder.physical:
            self.cancel_pending()
        self.emit(event)

    def cancel_pending(self):
        self.claim_until = 0
        if self.commands is not None:
            while True:
                try:
                    self.commands.get_nowait()
                except queue.Empty:
                    break

    def feed(self, line):
        self.decoder.feed(line)

    def send(self, *args):
        command = ['cec-ctl', '-d', self.device, '--skip-info', '--show-raw',
                   '--reply-to-followers', '--timeout', '750', *args]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=3)
            # Replies go to the transmit file handle; parse them here too.
            # Its first raw frame is our outgoing message, not a received event.
            self.decoder.transmitted = True
            for line in result.stdout.splitlines():
                self.feed(line.strip())
            # Successful cec-ctl versions may omit the Tx, OK status entirely.
            # Keep explicit failures visible even when the tool exits with zero.
            diagnostic = result.stdout + '\n' + result.stderr
            failure_status = re.search(
                r'\b(?:Tx|Rx),[^\r\n]*(?:NACK|Not Acknowledged|Arbitration Lost|Low Drive|'
                r'Error|Timeout|Timed Out|Max Retries|Aborted)\b', diagnostic, re.I)
            failure_ioctl = re.search(
                r'(?:CEC_TRANSMIT|transmit)[^\r\n]*(?:fail|error|timed out|invalid|not permitted)',
                diagnostic, re.I)
            failed = result.returncode != 0 or bool(failure_status or failure_ioctl)
            if failed:
                print(f'CEC command failed: {" ".join(args)}: {result.stderr.strip() or result.stdout[-240:].strip()}', flush=True)
            return not failed
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f'CEC command failed: {" ".join(args)}: {exc}', flush=True)
            return False

    def tick(self, now):
        if self.commands is not None:
            try:
                action = self.commands.get_nowait()
            except queue.Empty:
                action = None
            if action == 'cancel':
                self.claim_until = 0
                return
            if action == 'wake':
                # Wake must be the first message; some TVs need time to restore HPD.
                self.send('--to', '0', '--image-view-on')
                self.claim_until, self.next_claim = now+55, now+1
                self.next_poll = now+2
                return
            if action == 'standby':
                self.claim_until = 0
                self.send('--to', '0', '--standby')
                return
        if self.claim_until and now >= self.claim_until:
            self.claim_until = 0
        if self.claim_until and now >= self.next_claim:
            physical = self.decoder.physical
            if physical is not None and self.tv_power == 0:
                address = '.'.join(f'{(physical >> shift) & 15:x}' for shift in (12, 8, 4, 0))
                if self.send('--to', '15', '--active-source', f'phys-addr={address}'):
                    self.emit(('route', physical))
                    self.claim_until = 0
                    self.next_poll = now+30
            self.next_claim = now+2
        if now >= self.next_poll:
            # TCL announces input changes and its built-in source directly.
            # Asking for the active source while we are active just times out.
            self.send('--to', '0', '--give-device-power-status')
            self.next_poll = now+(2 if self.claim_until else 30)

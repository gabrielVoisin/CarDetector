"""Motorized barrier (BTS7960 / IBT-2 H-bridge + two limit switches) and HC-SR04 ultrasonic vehicle sensor.

Wiring of the Raspberry Pi 5 prototype (BCM numbers, see config.prototype.yaml and README):
  US_TRIG     GPIO23 (pin 16)  -> HC-SR04 Trig
  US_ECHO     GPIO24 (pin 18)  <- HC-SR04 Echo, through a 1 kΩ / 2 kΩ divider (Echo is 5 V)
  MOTOR_RPWM  GPIO18 (pin 12)  -> BTS7960 RPWM (forward)
  MOTOR_LPWM  GPIO19 (pin 35)  -> BTS7960 LPWM (backward)
  MOTOR_EN    GPIO25 (pin 22)  -> BTS7960 R_EN + L_EN (HIGH = driver enabled)
  BORDER_DOWN GPIO16 (pin 36)  <- lower limit switch to GND (internal pull-up, active LOW)
  BORDER_UP   GPIO26 (pin 37)  <- upper limit switch to GND (internal pull-up, active LOW)

Both devices plug into the agent's channel model: the ultrasonic sensor is read like a loop
detector (True = vehicle in front of it), and "pulsing" the barrier channel runs a full cycle
(open until BORDER_UP, hold, wait until the lane is clear, close until BORDER_DOWN).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

log = logging.getLogger("parking-agent")


@dataclass
class MotorBarrierSettings:
    channel: int                     # barrier_channel of the lane that drives it
    rpwm: int = 18                   # BCM pin -> BTS7960 RPWM
    lpwm: int = 19                   # BCM pin -> BTS7960 LPWM
    enable: int = 25                 # BCM pin -> BTS7960 R_EN + L_EN
    limit_up: int = 26               # BCM pin of BORDER_UP (switch to GND)
    limit_down: int = 16             # BCM pin of BORDER_DOWN (switch to GND)
    open_forward: bool = True        # True: RPWM (forward) raises the barrier
    speed: float = 0.6               # PWM duty 0..1
    travel_timeout_s: float = 8.0    # motor stops if the limit switch is not reached in time
    safety_channel: int | None = None  # ultrasonic channel: never close on a vehicle
    bounce_s: float = 0.02


@dataclass
class UltrasonicSettings:
    channel: int                     # loop_channel of the lane it watches
    trigger: int = 23                # BCM pin -> HC-SR04 Trig
    echo: int = 24                   # BCM pin <- HC-SR04 Echo (through the voltage divider)
    max_distance_m: float = 4.0
    presence_below_m: float = 1.5    # something closer than this = vehicle present
    interval_s: float = 0.1          # one measurement every interval_s
    stale_s: float = 1.0             # no valid echo for this long = sensor unreadable (None)


SPEED_OF_SOUND = 343.26  # m/s


class HcSr04:
    """One HC-SR04 measurement at a time, timed from the echo edges. Never blocks: no echo -> None.

    gpiozero's DistanceSensor waits forever for its first echo and keeps its last value when the echo
    stops, which would hide a dead sensor; this one reports it.
    """

    def __init__(self, trigger: int, echo: int):
        from gpiozero import DigitalInputDevice, DigitalOutputDevice  # imported only on a real Pi

        self.trig = DigitalOutputDevice(trigger)
        self.echo = DigitalInputDevice(echo, pull_up=False)
        self.factory = self.echo.pin_factory
        self._rise = None
        self._width = None
        self._done = threading.Event()
        self.echo.pin.edges = "both"
        self.echo.pin.when_changed = self._edge  # same hook as gpiozero's DistanceSensor

    def _edge(self, ticks, state) -> None:
        if state:
            self._rise = ticks
        elif self._rise is not None:
            self._width = self.factory.ticks_diff(ticks, self._rise)
            self._rise = None
            self._done.set()

    def measure(self, timeout_s: float = 0.06) -> float | None:
        """Distance in metres, or None when no echo came back."""
        self._done.clear()
        self._rise = self._width = None
        self.trig.on()
        time.sleep(0.00001)  # 10 µs trigger pulse
        self.trig.off()
        if not self._done.wait(timeout_s) or self._width is None:
            return None
        return self._width * SPEED_OF_SOUND / 2


class UltrasonicSensor:
    """Measures in the background; read() answers from the latest valid echo, or None if it is too old."""

    def __init__(self, s: UltrasonicSettings, measure: Callable[[], float | None] | None = None, start: bool = True):
        if measure is None:
            measure = HcSr04(s.trigger, s.echo).measure
        self.settings = s
        self._measure = measure
        self.distance: float | None = None
        self._at = 0.0
        self._lost_logged = False
        self._stop = threading.Event()
        if start:
            threading.Thread(target=self._run, name=f"ultrasonic-{s.channel}", daemon=True).start()

    def sample(self) -> None:
        try:
            d = self._measure()
        except Exception:  # noqa: BLE001 - a dead sensor must read as unreadable, not kill the thread
            log.exception("ultrasonic %s: measurement failed", self.settings.channel)
            d = None
        if d is not None:
            self.distance, self._at = min(d, self.settings.max_distance_m), time.monotonic()
            if self._lost_logged:
                log.info("ultrasonic %s: echo back", self.settings.channel)
                self._lost_logged = False
        elif not self._lost_logged and time.monotonic() - self._at > self.settings.stale_s:
            log.warning("ultrasonic %s: no echo (wiring, power or Echo divider?)", self.settings.channel)
            self._lost_logged = True

    def _run(self) -> None:
        while not self._stop.wait(self.settings.interval_s):
            self.sample()

    def stop(self) -> None:
        self._stop.set()

    def read(self) -> bool | None:
        """True = vehicle, False = clear, None = no valid echo for stale_s (sensor unreadable)."""
        if self.distance is None or time.monotonic() - self._at > self.settings.stale_s:
            return None
        return self.distance < self.settings.presence_below_m


class MotorBarrier:
    """One barrier cycle at a time; a new pulse while open just extends the hold."""

    def __init__(self, s: MotorBarrierSettings, safety: Callable[[], bool | None] | None = None,
                 motor_cls: Callable | None = None, output_cls: Callable | None = None,
                 button_cls: Callable | None = None, poll_s: float = 0.01):
        if motor_cls is None or output_cls is None or button_cls is None:
            from gpiozero import Button, Motor, OutputDevice  # imported only on a real Pi

            motor_cls, output_cls, button_cls = motor_cls or Motor, output_cls or OutputDevice, button_cls or Button
        self.s = s
        self.safety = safety
        self.poll_s = poll_s
        self.enable = output_cls(s.enable, initial_value=True)  # driver on; both PWM at 0 = motor braked
        self.motor = motor_cls(forward=s.rpwm, backward=s.lpwm, pwm=True)
        self.up = button_cls(s.limit_up, pull_up=True, bounce_time=s.bounce_s)
        self.down = button_cls(s.limit_down, pull_up=True, bounce_time=s.bounce_s)
        self._blind_logged = False
        self.fault: str | None = None        # "open_timeout" | "close_timeout" | None
        self._lock = threading.Lock()
        self._hold_until = 0.0
        self._thread: threading.Thread | None = None

    # ---- motor primitives -------------------------------------------------------------------
    def _drive(self, opening: bool) -> None:
        forward = opening == self.s.open_forward
        (self.motor.forward if forward else self.motor.backward)(self.s.speed)

    def _travel(self, opening: bool, stop_if: Callable[[], bool] | None = None) -> str:
        """Drive until the limit switch. Returns 'ok', 'timeout' or 'interrupted'."""
        limit = self.up if opening else self.down
        if limit.is_pressed:
            return "ok"
        self._drive(opening)
        deadline = time.monotonic() + self.s.travel_timeout_s
        try:
            while not limit.is_pressed:
                if stop_if and stop_if():
                    return "interrupted"
                if time.monotonic() > deadline:
                    return "timeout"
                time.sleep(self.poll_s)
            return "ok"
        finally:
            self.motor.stop()

    def _vehicle(self) -> bool:
        """Fail safe: an unreadable safety sensor counts as a vehicle, so the barrier stays open."""
        if self.safety is None:
            return False
        present = self.safety()
        if present is None and not self._blind_logged:
            log.warning("barrier %s: safety sensor unreadable, staying open", self.s.channel)
        self._blind_logged = present is None
        return present is not False

    # ---- cycle ----------------------------------------------------------------------------
    def _cycle(self) -> None:
        while True:
            if self._travel(True) == "timeout":
                self.fault = "open_timeout"
                log.error("barrier %s: BORDER_UP not reached in %.0f s, motor stopped", self.s.channel, self.s.travel_timeout_s)
                break
            while time.monotonic() < self._hold_until or self._vehicle():
                time.sleep(self.poll_s)
            result = self._travel(False, stop_if=self._vehicle)
            if result == "interrupted":  # vehicle under the barrier while closing: reopen
                log.warning("barrier %s: vehicle detected while closing, reopening", self.s.channel)
                continue
            if result == "timeout":
                self.fault = "close_timeout"
                log.error("barrier %s: BORDER_DOWN not reached in %.0f s, motor stopped", self.s.channel, self.s.travel_timeout_s)
            else:
                self.fault = None
            break
        with self._lock:
            self._thread = None

    def pulse(self, hold_s: float) -> None:
        with self._lock:
            self._hold_until = max(self._hold_until, time.monotonic() + hold_s)
            if self._thread is None:
                self._thread = threading.Thread(target=self._cycle, name=f"barrier-{self.s.channel}", daemon=True)
                self._thread.start()

    def busy(self) -> bool:
        with self._lock:
            return self._thread is not None


class MotorizedIO:
    """Wraps the main I/O backend: barrier and ultrasonic channels go to their own drivers."""

    def __init__(self, base, barriers: dict[int, MotorBarrier], sensors: dict[int, UltrasonicSensor]):
        self.base = base
        self.barriers = barriers
        self.sensors = sensors

    def read(self, channel: int) -> bool | None:
        if channel in self.sensors:
            return self.sensors[channel].read()
        return self.base.read(channel)

    def pulse(self, channel: int, seconds: float) -> None:
        if channel in self.barriers:
            self.barriers[channel].pulse(seconds)
        else:
            self.base.pulse(channel, seconds)

    def __getattr__(self, name):  # plate_of, camera_ok, NetworkIO helpers...
        return getattr(self.base, name)


def wrap(base, cfg):
    if not cfg.motor_barriers and not cfg.ultrasonic_sensors:
        return base
    sensors = {s.channel: UltrasonicSensor(s) for s in cfg.ultrasonic_sensors}
    barriers = {}
    for b in cfg.motor_barriers:
        sensor = sensors.get(b.safety_channel) if b.safety_channel is not None else None
        barriers[b.channel] = MotorBarrier(b, safety=sensor.read if sensor else None)
    return MotorizedIO(base, barriers, sensors)


def bench_test() -> None:
    """Bench test of the wiring without the server: python -m agent.barrier [-c config.yaml] cycle|distance|switches"""
    import argparse

    from agent import config as config_mod

    parser = argparse.ArgumentParser(prog="python -m agent.barrier")
    parser.add_argument("-c", "--config", help="path to config.yaml")
    parser.add_argument("action", choices=["cycle", "distance", "switches"])
    parser.add_argument("--hold", type=float, default=3.0, help="seconds the barrier stays open (cycle)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    io = wrap(None, config_mod.load(args.config))
    if io is None:
        raise SystemExit("no motor_barriers / ultrasonic_sensors in the configuration")
    if args.action == "distance":
        for _ in range(20):
            for ch, sensor in io.sensors.items():
                d = sensor.distance
                print(f"channel {ch}: {'no echo' if d is None else f'{d:.2f} m'}  vehicle={sensor.read()}")
            time.sleep(0.5)
    elif args.action == "switches":
        for _ in range(40):
            for ch, b in io.barriers.items():
                print(f"barrier {ch}: BORDER_UP={b.up.is_pressed} BORDER_DOWN={b.down.is_pressed}")
            time.sleep(0.25)
    else:
        for b in io.barriers.values():
            b.pulse(args.hold)
        while any(b.busy() for b in io.barriers.values()):
            time.sleep(0.1)
        for ch, b in io.barriers.items():
            print(f"barrier {ch}: {'OK' if b.fault is None else b.fault}")


if __name__ == "__main__":
    bench_test()

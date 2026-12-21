"""Motor barrier (BTS7960 + limit switches) and ultrasonic sensor, with fake gpiozero devices."""

from __future__ import annotations

import threading
import time
import unittest

from agent.barrier import MotorBarrier, MotorBarrierSettings, MotorizedIO, UltrasonicSensor, UltrasonicSettings


class FakeRig:
    """A barrier arm that moves while the motor runs; limit switches close at both ends."""

    def __init__(self, travel_steps=5, stuck=False):
        self.pos, self.top, self.stuck = 0, travel_steps, stuck
        self.direction = 0
        self.log = []
        rig = self

        class Motor:
            def __init__(self, forward, backward, pwm):
                rig.pins = (forward, backward)

            def forward(self, speed):
                rig.direction = 1
                rig.log.append("up")

            def backward(self, speed):
                rig.direction = -1
                rig.log.append("down")

            def stop(self):
                rig.direction = 0

        class Output:
            def __init__(self, pin, initial_value=False):
                rig.enabled = initial_value

        class Button:
            def __init__(self, pin, pull_up, bounce_time):
                self.pin = pin

            @property
            def is_pressed(self):
                rig.step()
                return rig.pos >= rig.top if self.pin == 26 else rig.pos <= 0

        self.Motor, self.Output, self.Button = Motor, Output, Button
        self.lock = threading.Lock()

    def step(self):
        with self.lock:
            if not self.stuck:
                self.pos = max(0, min(self.top, self.pos + self.direction))


def barrier(rig, safety=None, **kw):
    s = MotorBarrierSettings(channel=911, travel_timeout_s=kw.pop("timeout", 1.0), **kw)
    return MotorBarrier(s, safety=safety, motor_cls=rig.Motor, output_cls=rig.Output, button_cls=rig.Button, poll_s=0.001)


def wait(b, limit=3.0):
    end = time.monotonic() + limit
    while b.busy() and time.monotonic() < end:
        time.sleep(0.005)


class BarrierTest(unittest.TestCase):
    def test_full_cycle_uses_the_file_pins(self):
        rig = FakeRig()
        b = barrier(rig)
        self.assertEqual(rig.pins, (18, 19))
        self.assertTrue(rig.enabled)
        b.pulse(0.05)
        wait(b)
        self.assertIsNone(b.fault)
        self.assertEqual(rig.pos, 0)
        self.assertEqual(rig.log, ["up", "down"])

    def test_waits_for_vehicle_to_leave_and_reopens(self):
        rig = FakeRig(travel_steps=50)
        vehicle = {"present": False}
        b = barrier(rig, safety=lambda: vehicle["present"])
        b.pulse(0.0)
        while "down" not in rig.log:
            time.sleep(0.001)
        vehicle["present"] = True          # car under the arm while it closes
        time.sleep(0.05)
        vehicle["present"] = False
        wait(b)
        self.assertIn("up", rig.log[1:])  # it went back up
        self.assertEqual(rig.pos, 0)
        self.assertIsNone(b.fault)

    def test_limit_switch_never_reached(self):
        rig = FakeRig(stuck=True)
        b = barrier(rig, timeout=0.05)
        b.pulse(0.0)
        wait(b)
        self.assertEqual(b.fault, "open_timeout")
        self.assertEqual(rig.direction, 0)  # motor stopped

    def test_inverted_direction(self):
        rig = FakeRig()
        barrier(rig, open_forward=False).pulse(0.0)
        time.sleep(0.01)
        self.assertEqual(rig.log[0], "down")


class UltrasonicTest(unittest.TestCase):
    def sensor(self, values, **kw):
        it = iter(values)
        return UltrasonicSensor(UltrasonicSettings(channel=901, **kw), measure=lambda: next(it), start=False)

    def test_presence_threshold(self):
        sensor = self.sensor([0.8, 3.0])
        self.assertIsNone(sensor.read())      # nothing measured yet: unreadable, never blocks
        sensor.sample()
        self.assertTrue(sensor.read())
        sensor.sample()
        self.assertFalse(sensor.read())

    def test_lost_echo_reads_unreadable(self):
        sensor = self.sensor([0.8, None], stale_s=0.05)
        sensor.sample()
        sensor.sample()                       # echo lost: last value still fresh
        self.assertTrue(sensor.read())
        time.sleep(0.06)
        self.assertIsNone(sensor.read())      # stale: no longer trusted

    def test_barrier_stays_open_while_sensor_unreadable(self):
        rig = FakeRig()
        reading = {"v": None}
        b = barrier(rig, safety=lambda: reading["v"])
        b.pulse(0.0)
        time.sleep(0.05)
        self.assertEqual(rig.log, ["up"])     # never started closing
        reading["v"] = False
        wait(b)
        self.assertEqual(rig.log, ["up", "down"])
        self.assertEqual(rig.pos, 0)

    def test_routing(self):
        class Base:
            def read(self, ch):
                return "base"

            def pulse(self, ch, s):
                self.pulsed = ch

        class Sensor:
            def read(self):
                return True

        class Barrier:
            def pulse(self, s):
                self.held = s

        base, bar = Base(), Barrier()
        io = MotorizedIO(base, {911: bar}, {901: Sensor()})
        self.assertTrue(io.read(901))
        self.assertEqual(io.read(5), "base")
        io.pulse(911, 5)
        io.pulse(912, 1)
        self.assertEqual((bar.held, base.pulsed), (5, 912))


if __name__ == "__main__":
    unittest.main()

"""DiSEqC input selection when the tuner worker takes over the frontend."""
from dataclasses import dataclass


@dataclass(frozen=True)
class SwitchRoute:
    committed: int = -1       # A..D = 0..3
    uncommitted: int = 0      # 1..16, zero disables
    burst: str = "none"
    order: str = "ct"
    repeats: int = 0
    sequence_repeat: bool = False

    def steps(self, horizontal, high_band, sec, command_13v):
        if self.committed == -1 and not self.uncommitted and self.burst == "none":
            return []
        steps = [("quiet", sec.delay_after_continuous_tone_disable_before_diseqc.value),
                 ("power13" if command_13v else "power",
                  max(sec.delay_after_change_voltage_before_switch_command.value,
                      sec.delay_after_enable_voltage_before_switch_command.value))]
        commands = []
        if self.committed >= 0:
            commands.append(("committed", 0xf0 | self.committed << 2 | int(horizontal) << 1 | int(high_band)))
        if self.uncommitted:
            commands.append(("uncommitted", 0xef + self.uncommitted))
        if self.order in ("uct", "tuc"):
            commands.reverse()
        burst = [] if self.burst == "none" else [
            ("burst", int(self.burst == "B")), ("wait", sec.delay_after_toneburst.value)]
        gap = sec.delay_between_diseqc_repeats.value
        if self.repeats and len(commands) == 2:
            gap = max(0, (gap - 54) // 2)  # same spacing as Enigma2 SEC
        passes = 1 << self.repeats
        for seq in range(1 + self.sequence_repeat):
            if seq:
                steps.append(("wait", sec.delay_before_sequence_repeat.value))
            if self.order.startswith("t"):
                steps.extend(burst)
            for repeat in range(passes):
                for i, (command, data) in enumerate(commands):
                    last = repeat == passes - 1 and i == len(commands) - 1
                    steps.append((("repeat_" if repeat else "") + command, data))
                    steps.append(("wait", sec.delay_after_last_diseqc_command.value if last else gap))
            if not self.order.startswith("t"):
                steps.extend(burst)
        return steps


def simple_route(nim, satellite):
    mode = nim.diseqcMode.value
    if mode in ("positioner", "positioner_select"):
        return SwitchRoute()
    ports = {"single": "A", "toneburst_a_b": "AB", "diseqc_a_b": "AB", "diseqc_a_b_c_d": "ABCD"}
    for index, letter in enumerate(ports.get(mode, "")):
        if getattr(nim, "diseqc" + letter).orbital_position == satellite:
            if mode == "toneburst_a_b":
                return SwitchRoute(burst=letter)
            if mode == "single" and not nim.simpleSingleSendDiSEqC.value:
                return SwitchRoute()
            return SwitchRoute(committed=index)
    return None


def advanced_route(lnb):
    mode = lnb.diseqcMode.value
    if mode == "none":
        return SwitchRoute()
    if mode not in ("1_0", "1_1", "1_2"):
        return None
    ports = {"none": -1, "AA": 0, "AB": 1, "BA": 2, "BB": 3}
    committed = lnb.commitedDiseqcCommand.value
    if committed not in ports:
        return None
    extended = mode != "1_0"
    return SwitchRoute(ports[committed], int(lnb.uncommittedDiseqcCommand.value) if extended else 0,
                       lnb.toneburst.value, lnb.commandOrder.value if extended else lnb.commandOrder1_0.value,
                       ("none", "one", "two", "three").index(lnb.diseqcRepeats.value) if extended else 0,
                       lnb.sequenceRepeat.value)

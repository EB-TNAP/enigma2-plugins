"""Blindscan result lines: DVB-S2X carriers with and without DVB-S2X in Enigma2."""
from pathlib import Path
import textwrap
import types

import pytest

SRC = Path(__file__).parents[1] / "src"
S2X_FEC = ("13_45", "9_20", "8_15", "11_20", "5_9", "26_45", "28_45", "23_36", "25_36", "32_45", "13_18", "11_15", "7_9", "77_90")


def make_parm(with_s2x):
    attrs = dict(System_DVB_S=0, System_DVB_S2=1,
        Modulation_Auto=0, Modulation_QPSK=1, Modulation_8PSK=2, Modulation_QAM16=3, Modulation_16APSK=4, Modulation_32APSK=5,
        Inversion_Off=0, Inversion_On=1, Inversion_Unknown=2,
        FEC_Auto=0, FEC_1_2=1, FEC_2_3=2, FEC_3_4=3, FEC_5_6=4, FEC_7_8=5, FEC_8_9=6, FEC_3_5=7, FEC_4_5=8, FEC_9_10=9, FEC_None=15,
        RollOff_alpha_0_35=0, RollOff_alpha_0_25=1, RollOff_alpha_0_20=2, RollOff_auto=3,
        Pilot_Off=0, Pilot_On=1, Pilot_Unknown=2,
        Polarisation_Horizontal=0, Polarisation_Vertical=1, Polarisation_CircularLeft=2, Polarisation_CircularRight=3,
        PLS_Root=0, PLS_Gold=1, No_Stream_Id_Filter=-1, No_T2MI_PLP_Id=-1, T2MI_Default_Pid=4096)
    if with_s2x:
        attrs.update(System_DVB_S2X=2, Modulation_8APSK_L=6, Modulation_16APSK_L=7, Modulation_32APSK_L=8,
            RollOff_alpha_0_15=4, RollOff_alpha_0_10=5, RollOff_alpha_0_05=6)
        attrs.update({"FEC_" + name: 16 + index for index, name in enumerate(S2X_FEC)})
    return type("eDVBFrontendParametersSatellite", (), attrs)


def function(path, name, env):
    text = (SRC / path).read_text()
    start = text.index("\tdef %s(" % name)
    end = text.find("\n\tdef ", start + 1)
    exec(textwrap.dedent(text[start:end if end >= 0 else len(text)].replace("\t", "    ")), env)
    return env[name]


@pytest.fixture(params=[True, False], ids=["enigma2 with DVB-S2X", "enigma2 without"])
def engine(request):
    parm = make_parm(request.param)
    bsconfig = {}
    text = (SRC / "bsconfig.py").read_text()
    exec(text[text.index("# DVB-S2X code rates"):], bsconfig)
    env = dict(eDVBFrontendParametersSatellite=parm, bsconfig=types.SimpleNamespace(**bsconfig),
        getMisPlsValue=lambda data, index, default: int(data[index]) if len(data) > index else default,
        root2gold=lambda code: code, print=lambda *a, **k: None)
    owner = types.SimpleNamespace(orb_position=2629)
    parse = function("bsengine.py", "_parseResultLine", env)
    is_s2x = function("bsengine.py", "isS2X", env)
    return types.SimpleNamespace(parm=parm, with_s2x=request.param, names=bsconfig["s2xNames"],
        parse=lambda line: parse(owner, line.split()), isS2X=lambda p: is_s2x(owner, p))


def test_s2x_carrier_keeps_its_system_and_values(engine):
    p = engine.parse("OK VERTICAL 4119000 34285000 DVB-S2X INVERSION_AUTO PILOT_OFF FEC_25_36 16APSK ROLLOFF_5")
    assert p is not None and engine.isS2X(p)
    assert (p.frequency, p.symbol_rate, p.modulation) == (4119000, 34285000, engine.parm.Modulation_16APSK)
    if engine.with_s2x:
        assert (p.system, p.fec, p.rolloff) == (engine.parm.System_DVB_S2X, engine.parm.FEC_25_36, engine.parm.RollOff_alpha_0_05)
    else:  # tuned as DVB-S2 with automatic values, as before
        assert (p.system, p.fec, p.rolloff) == (engine.parm.System_DVB_S2, engine.parm.FEC_Auto, engine.parm.RollOff_auto)


def test_linear_constellation(engine):
    p = engine.parse("OK HORIZONTAL 11900000 20000000 DVB-S2X INVERSION_AUTO PILOT_ON FEC_5_9 16APSK_L ROLLOFF_10")
    assert p is not None and engine.isS2X(p)
    assert p.modulation == (engine.parm.Modulation_16APSK_L if engine.with_s2x else engine.parm.Modulation_Auto)


def test_plain_carriers_are_unchanged(engine):
    p = engine.parse("OK VERTICAL 12021803 2275000 DVB-S2 INVERSION_AUTO PILOT_OFF FEC_3_4 QPSK ROLLOFF_20")
    assert (p.system, p.fec, p.modulation, p.rolloff) == (engine.parm.System_DVB_S2, engine.parm.FEC_3_4, engine.parm.Modulation_QPSK, engine.parm.RollOff_alpha_0_20)
    assert not engine.isS2X(p)
    s = engine.parse("OK VERTICAL 12016403 291000 DVB-S INVERSION_AUTO PILOT_AUTO FEC_2_3 QPSK ROLLOFF_AUTO")
    assert s.system == engine.parm.System_DVB_S and not engine.isS2X(s)


def test_s2x_reported_with_automatic_values_is_still_named(engine):
    # the vendor tools give DVB-S2X with FEC_AUTO
    p = engine.parse("OK VERTICAL 4119000 34285000 DVB-S2X INVERSION_AUTO PILOT_AUTO FEC_AUTO AUTO ROLLOFF_AUTO")
    assert p is not None and engine.isS2X(p) and p.fec == engine.parm.FEC_Auto


def test_unknown_modulation_drops_the_line(engine):
    assert engine.parse("OK VERTICAL 4119000 34285000 DVB-S2 INVERSION_AUTO PILOT_OFF FEC_3_4 64QAM ROLLOFF_20") is None


def test_display_names(engine):
    system, fec, modulation = engine.names(engine.parm)
    if engine.with_s2x:
        assert system == {2: "DVB-S2X"} and fec[engine.parm.FEC_25_36] == "25/36" and len(fec) == 14
        assert modulation[engine.parm.Modulation_16APSK_L] == "16APSK-L"
    else:
        assert system == {} and fec == {} and modulation == {}

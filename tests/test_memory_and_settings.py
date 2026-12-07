import json


from memcheck import run as memrun

from app.analysis.rules import PatternRule
from app.config.settings import SCHEMA_VERSION, Settings
from app.devices.specs import KIND_PPK2, KIND_UART, Ppk2Params, SourceSpec, UartParams


def test_long_run_memory_is_bounded_with_four_devices_and_recording(tmp_path):
    """4 x 100 kSa/s + 2 chatty UARTs + recording for 40 s: resident memory must stop growing."""
    series, snap, path = memrun(40.0, retention_s=5.0, record=True, tmp=tmp_path, max_log_lines=2000)
    rss = [r for _t, r, _n, _l in series]
    warm = rss[len(rss) // 3:]                      # after buffers have filled
    assert max(warm) - min(warm) < 6.0, f"RSS drifted {max(warm) - min(warm):.1f} MB: {rss}"
    assert series[-1][2] > 12_000_000                # >12 M samples really flowed
    assert series[-1][3] <= 2000                     # live log is capped
    assert all(h.dropped_exact == 0 for h in snap.values())
    size = sum(f.stat().st_size for f in (path / "power").glob("*.f32"))
    assert size > 40_000_000                         # ...and all of it reached the disk


def test_settings_roundtrip_atomic_and_versioned(tmp_path):
    s = Settings(tmp_path / "cfg" / "settings.json")
    a = SourceSpec.new(KIND_PPK2, "Board A", "#ff0000")
    a.params = Ppk2Params(port="COM7", mode="source", source_mv=1800, spike_filter=False).to_dict()
    b = SourceSpec.new(KIND_UART, "Console", "#00ff00")
    b.params = UartParams(port="COM9", baudrate=921600, parity="E", stopbits=2.0, rtscts=True).to_dict()
    s.set_sources([a, b])
    s.set_rules([PatternRule("boot", "BOOT", color="#123456")])
    s.save_profile("lab", [a, b], s.get_rules())
    s.save_workspace("mine", {"tabs": [{"name": "x", "panels": [], "layout": ""}], "current": 0})
    s.prefs["retention_s"] = 30
    s.save()
    assert not list((tmp_path / "cfg").glob("*.tmp"))                # atomic write leaves no temp file
    raw = json.loads((tmp_path / "cfg" / "settings.json").read_text())
    assert raw["schema_version"] == SCHEMA_VERSION

    t = Settings(tmp_path / "cfg" / "settings.json")
    t.load()
    sa, sb = t.get_sources()
    assert (sa.name, sa.color, sa.ppk2().port, sa.ppk2().mode, sa.ppk2().source_mv, sa.ppk2().spike_filter) == \
           ("Board A", "#ff0000", "COM7", "source", 1800, False)
    assert (sb.uart().baudrate, sb.uart().parity, sb.uart().stopbits, sb.uart().rtscts) == (921600, "E", 2.0, True)
    assert t.get_rules()[0].name == "boot" and t.prefs["retention_s"] == 30
    assert t.prefs["refresh_hz"] == 30                                # new defaults fill in missing prefs
    specs, rules = t.load_profile("lab")
    assert [x.id for x in specs] == [a.id, b.id] and rules[0].pattern == "BOOT"
    assert t.workspace_names() == ["mine"]
    t.delete_profile("lab")
    assert t.profile_names() == []


def test_corrupt_settings_do_not_prevent_startup_and_are_kept_aside(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text("{ this is not json")
    s = Settings(p)
    s.load()
    assert s.get_sources() == [] and "unreadable" in s.load_warning
    assert list(tmp_path.glob("settings.corrupt-*.json"))              # evidence preserved
    s.save()                                                            # and a fresh file can be written
    Settings(p).load()


def test_newer_settings_are_flagged_and_unknown_fields_survive(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"schema_version": SCHEMA_VERSION + 5, "future_field": {"x": 1}, "sources": []}))
    s = Settings(p)
    s.load()
    assert "newer version" in s.load_warning
    s.save()
    assert json.loads(p.read_text())["future_field"] == {"x": 1}


def test_unknown_source_fields_are_ignored_for_forward_compatibility():
    spec = SourceSpec.from_dict({"id": "x", "kind": "uart", "name": "n", "unknown": 1, "params": {"port": "COM1", "zzz": 2}})
    assert spec.uart().port == "COM1"

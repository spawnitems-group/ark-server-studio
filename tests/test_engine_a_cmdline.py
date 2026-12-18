"""ENGINE-A: command-line builder golden tests (ARCHITECTURE.md §8)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config_store as cs  # noqa: E402
from app.instance import (CmdlineError, build_cmdline, fmt_value, mask_cmdline, mods_for,  # noqa: E402
                          split_windows_cmdline, cmdline_has_port)

EXE = r"C:\ArkServer\server\ShooterGame\Binaries\Win64\ArkAscendedServer.exe"


def srv(**kw):
    s = cs.new_server("Mein ARK Server", "TheIsland_WP", "i_1")
    s.update(kw)
    return s


INST = {"id": "i_1", "path": r"C:\ArkServer\server", "admin_password": "Adm1nPw42"}


class StubCatalog:
    """Stand-in for services.catalog (SETTINGS) with the documented helper signatures."""

    def cmdline_overrides(self, server, install=None, servers=None):
        return ["?DifficultyOffset=1", "?SessionName=evil", "?XPMultiplier=2.5"]

    def cmdline_switches(self, server, install=None):
        return ["-NoWildBabies", "-ActiveEvent=Summer"]

    def cluster_transfer_options(self, cluster):
        return ["?PreventDownloadSurvivors=False", "?TributeItemExpirationSeconds=86400"]


class CmdlineGolden(unittest.TestCase):
    def test_single_server_golden(self):
        cmd = build_cmdline(EXE, srv(), INST, catalog=False)
        self.assertEqual(
            cmd,
            '"C:\\ArkServer\\server\\ShooterGame\\Binaries\\Win64\\ArkAscendedServer.exe" '
            '"TheIsland_WP?listen?SessionName=Mein ARK Server?RCONEnabled=True?RCONPort=27020?'
            'ServerAdminPassword=Adm1nPw42" -port=7777 -WinLiveMaxPlayers=20 -ServerPlatform=ALL -servergamelog '
            '-NoBattlEye')

    def test_url_without_spaces_is_not_quoted_and_admin_password_is_last(self):
        cmd = build_cmdline(EXE, srv(session_name="SpawnItems", server_password="join123"), INST, catalog=False)
        tok = split_windows_cmdline(cmd)
        self.assertEqual(tok[1], "TheIsland_WP?listen?SessionName=SpawnItems?RCONEnabled=True?RCONPort=27020?"
                                 "ServerPassword=join123?ServerAdminPassword=Adm1nPw42")
        self.assertTrue(tok[1].endswith("?ServerAdminPassword=Adm1nPw42"))

    def test_cluster_golden_with_mods_passwords_spaces(self):
        cl = cs.new_cluster("Cluster", "")
        cl.update({"cluster_id": "si-abc123def0", "dir": "D:\\Ark Cluster\\", "platforms": "PC+XSX",
                   "transfer": {"PreventDownloadSurvivors": False, "TributeItemExpirationSeconds": 86400}})
        s = srv(map="Ragnarok_WP", session_name="Spawn Ragnarok", server_password="pw", battleye=True,
                ports={"game": 7779, "rcon": 27021}, player_slots=40, alt_save_dir="s_rag",
                mods=[{"id": "928793", "enabled": True}, {"id": "111", "enabled": False},
                      {"id": "928708", "enabled": True}, {"id": "928793", "enabled": True}],
                passive_mods=["555", "928708"], extra_args="-ForceAllowCaveFlyers")
        inst = dict(INST, path=r"C:\Program Files\Ark Server")
        exe = r"C:\Program Files\Ark Server\ShooterGame\Binaries\Win64\ArkAscendedServer.exe"
        cmd = build_cmdline(exe, s, inst, cl, catalog=False)
        self.assertEqual(
            cmd,
            '"C:\\Program Files\\Ark Server\\ShooterGame\\Binaries\\Win64\\ArkAscendedServer.exe" '
            '"Ragnarok_WP?listen?SessionName=Spawn Ragnarok?RCONEnabled=True?RCONPort=27021?ServerPassword=pw?'
            'AltSaveDirectoryName=s_rag?PreventDownloadSurvivors=False?TributeItemExpirationSeconds=86400?'
            'ServerAdminPassword=Adm1nPw42" -port=7779 -WinLiveMaxPlayers=40 -ServerPlatform=PC+XSX '
            '-servergamelog -mods=928793,928708 -passivemods=555 -clusterid=si-abc123def0 '
            '-ClusterDirOverride="D:\\Ark Cluster" -NoTransferFromFiltering -ForceAllowCaveFlyers')
        argv = split_windows_cmdline(cmd)
        self.assertEqual(argv[0], exe)
        self.assertIn("-ClusterDirOverride=D:\\Ark Cluster", argv)     # value survives Windows argv parsing
        self.assertNotIn("-NoBattlEye", argv)
        self.assertTrue(cmdline_has_port(cmd, 7779))
        self.assertFalse(cmdline_has_port(cmd, 777))

    def test_catalog_helpers_are_used_when_available(self):
        cl = cs.new_cluster("C", "")
        cl.update({"cluster_id": "si-0123456789", "dir": r"D:\c"})
        warnings = []
        cmd = build_cmdline(EXE, srv(), INST, cl, catalog=StubCatalog(), warnings=warnings)
        url = split_windows_cmdline(cmd)[1]
        self.assertIn("?DifficultyOffset=1?XPMultiplier=2.5?PreventDownloadSurvivors=False", url)
        self.assertNotIn("SessionName=evil", url)                     # reserved keys are never overridden
        self.assertTrue(url.endswith("ServerAdminPassword=Adm1nPw42"))
        self.assertIn("-NoWildBabies -ActiveEvent=Summer", cmd)
        self.assertTrue(any(w["key"] == "warn.override_reserved" for w in warnings))

    def test_fallback_overrides_and_float_format(self):
        warnings = []
        s = srv(overrides={"GameUserSettings.ini|ServerSettings|DifficultyOffset": 0.000001,
                           "GameUserSettings.ini|ServerSettings|AllowHitMarkers": False,
                           "RCONPort": 1234})
        cmd = build_cmdline(EXE, s, INST, catalog=False, warnings=warnings)
        self.assertIn("?DifficultyOffset=0.000001?AllowHitMarkers=False?", cmd)
        self.assertNotIn("RCONPort=1234", cmd)
        self.assertEqual(fmt_value(2.50), "2.5")
        self.assertEqual(fmt_value(True), "True")
        self.assertEqual(fmt_value(3.0), "3")

    def test_forbidden_characters_rejected(self):
        for bad in ({"session_name": "Foo?ServerAdminPassword=x"}, {"session_name": 'Say "hi"'},
                    {"server_password": "a?b"}, {"session_name": "line\nbreak"}):
            with self.assertRaises(CmdlineError, msg=str(bad)) as ctx:
                build_cmdline(EXE, srv(**bad), INST, catalog=False)
            self.assertEqual(ctx.exception.key, "error.cmdline_forbidden_chars")
        with self.assertRaises(CmdlineError):
            build_cmdline(EXE, srv(), dict(INST, admin_password="has space"), catalog=False)
        with self.assertRaises(CmdlineError):
            build_cmdline(EXE, srv(extra_args='-foo="unbalanced'), INST, catalog=False)
        with self.assertRaises(CmdlineError):
            build_cmdline(EXE, srv(mods=[{"id": "12a", "enabled": True}]), INST, catalog=False)
        with self.assertRaises(CmdlineError):
            build_cmdline(EXE, srv(platforms="PC+SWITCH"), INST, catalog=False)
        with self.assertRaises(CmdlineError):
            build_cmdline('C:\\bad"path\\x.exe', srv(), INST, catalog=False)

    def test_map_mod_first_and_never_duplicated(self):
        s = srv(map="BobsMissions_WP", mods=[{"id": "928793", "enabled": True}, {"id": "1005639", "enabled": True}])
        self.assertEqual(mods_for(s)[0], ["928793", "1005639"])          # already present: order kept
        s2 = srv(map="BobsMissions_WP", mods=[{"id": "928793", "enabled": True}])
        self.assertEqual(mods_for(s2)[0], ["1005639", "928793"])          # map mod first
        self.assertIn("-mods=1005639 ", build_cmdline(EXE, srv(map="BobsMissions_WP"), INST, catalog=False) + " ")

    def test_no_empty_mods_param(self):
        cmd = build_cmdline(EXE, srv(mods=[{"id": "1", "enabled": False}]), INST, catalog=False)
        self.assertNotIn("-mods", cmd)
        self.assertNotIn("-passivemods", cmd)

    def test_safe_mode_and_mods_override(self):
        s = srv(map="Svartalfheim_WP", mods=[{"id": "928793", "enabled": True}], passive_mods=["77"],
                extra_args="-UseDynamicConfig")
        safe = build_cmdline(EXE, s, INST, catalog=False, safe_mode=True)
        self.assertIn("-mods=962796", safe)                 # the mod map's own mod stays (map cannot load without)
        self.assertNotIn("928793", safe)
        self.assertNotIn("-passivemods", safe)
        self.assertNotIn("-UseDynamicConfig", safe)
        ov = build_cmdline(EXE, s, INST, catalog=False, mods_override=["1", "2"])
        self.assertIn("-mods=962796,1,2", ov)

    def test_password_with_spaces_is_fully_masked(self):
        from tools.fake_asa import _mask
        cmd = build_cmdline(EXE, srv(server_password="private secret"), INST, catalog=False)
        for mask in (mask_cmdline, _mask):
            self.assertNotIn("secret", mask(cmd))
            self.assertIn("ServerAdminPassword=********", mask(cmd))

    def test_mask(self):
        cmd = build_cmdline(EXE, srv(server_password="pw1"), INST, catalog=False)
        m = mask_cmdline(cmd)
        self.assertNotIn("Adm1nPw42", m)
        self.assertNotIn("pw1", m)
        self.assertIn("ServerAdminPassword=********", m)
        self.assertEqual(build_cmdline(EXE, srv(server_password="pw1"), INST, catalog=False, mask=True), m)

    def test_split_windows_cmdline_rules(self):
        self.assertEqual(split_windows_cmdline(r'"a b" c\d "e\"f" g\\"h i"'), ["a b", r"c\d", 'e"f', r"g\h i"])


if __name__ == "__main__":
    unittest.main()

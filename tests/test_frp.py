"""Exercise frpc image installation and the shared A/B configuration mount."""
import configparser
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import test_anima_init as boot_tests


UBUNTU = Path(__file__).resolve().parents[1]
CLIENT = Path("usr/local/bin/frpc")
GENERATOR = Path("usr/lib/systemd/system-generators/frpc-generator")
EXAMPLE = Path("etc/frp/frpc.toml.example")
TEMPLATE = "/etc/systemd/system/frpc@.service"


class FrpcImageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="anima-frp-test-")
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.root = self.work / "binary"
        self.root.mkdir()
        (self.work / "overlay-anima").symlink_to(UBUNTU / "overlay-anima",
                                                  target_is_directory=True)

    def build(self, hostname="anima"):
        builder = (UBUNTU / "mk-ubuntu-rootfs.sh").read_text()
        overlay = builder.split("# overlay-anima folder", 1)[1]
        overlay = overlay.split("## hack the serial", 1)[0]
        environment = {**os.environ, "RK_ROOTFS_HOSTNAME": hostname,
                       "TARGET_ROOTFS_DIR": str(self.root)}
        return subprocess.run(["bash", "-ec", 'sudo() { "$@"; }\n' + overlay], cwd=self.work,
                              env=environment, capture_output=True, text=True)

    def test_anima_server_installs_only_client_and_generator(self):
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        client = self.root / CLIENT
        self.assertTrue(client.is_file(), "frpc was not installed")
        self.assertEqual(client.read_bytes(), (UBUNTU / "overlay-anima" / CLIENT).read_bytes())
        self.assertEqual(client.stat().st_mode & 0o777, 0o755)
        self.assertFalse((self.root / "usr/local/bin/frps").exists())
        generator = self.root / GENERATOR
        self.assertTrue(os.access(generator, os.X_OK), "frpc generator is not executable")
        wants = self.root / "etc/systemd/system/multi-user.target.wants"
        self.assertEqual(list(wants.glob("frpc@*.service")), [])
        self.assertEqual(list((self.root / EXAMPLE.parent).iterdir()), [self.root / EXAMPLE],
                         "factory image must contain only the inactive FRP example")

    def test_other_board_does_not_install_frpc(self):
        result = self.build("ubuntu")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / CLIENT).exists())
        self.assertFalse((self.root / GENERATOR).exists())

    def test_template_uses_isolated_credentials_without_waiting_for_network(self):
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        unit = configparser.ConfigParser(interpolation=None)
        unit.read(self.root / "etc/systemd/system/frpc@.service")
        self.assertEqual(unit["Unit"]["After"], "network.target")
        self.assertNotIn("network-online.target", str(dict(unit["Unit"])))
        self.assertEqual(unit["Unit"]["ConditionFileNotEmpty"],
                         "/etc/frp/%i.toml")
        self.assertEqual(unit["Unit"]["ConditionFileIsExecutable"], "/usr/local/bin/frpc")
        self.assertEqual(unit["Unit"]["RequiresMountsFor"], "/etc/frp")
        self.assertEqual(unit["Service"]["DynamicUser"], "yes")
        self.assertNotIn("User", unit["Service"])
        self.assertEqual(unit["Service"]["LoadCredential"],
                         "frpc.toml:/etc/frp/%i.toml")
        self.assertEqual(unit["Service"]["ExecStart"],
                         "/usr/local/bin/frpc -c ${CREDENTIALS_DIRECTORY}/frpc.toml")
        self.assertEqual(unit["Service"]["Restart"], "always")

    def run_generator(self, output):
        if not (self.root / "bin/sh").exists():
            if not (self.root / "bin").exists():
                (self.root / "bin").symlink_to("usr/bin")
            copied = {}
            for name in ("sh", "mkdir", "ln", "stat"):
                boot_tests.copy_tool(self.root, name, copied)
        (self.root / output.lstrip("/")).mkdir(parents=True)
        result = subprocess.run(["chroot", str(self.root), "/" + str(GENERATOR), output],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        wants = self.root / output.lstrip("/") / "multi-user.target.wants"
        return {link.name: os.readlink(link) for link in wants.glob("*.service")}

    @unittest.skipUnless(os.geteuid() == 0, "requires isolated chroot")
    def test_generator_discovers_only_active_safe_config_files(self):
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        configs = self.root / "etc/frp"
        configs.chmod(0o700)
        for name in ("cloud-a", "cloud-b.prod_1"):
            (configs / f"{name}.toml").write_text("synthetic")
        for name in ("bad name.toml", "bad%.toml", "a" * 243 + ".toml",
                     ".hidden.toml", "pending.toml.new", "disabled.toml.disabled"):
            (configs / name).write_text("ignored")
        (configs / "empty.toml").touch()
        (configs / "directory.toml").mkdir()
        (configs / "alias.toml").symlink_to("cloud-a.toml")
        foreign = configs / "foreign.toml"
        foreign.write_text("ignored")
        os.chown(foreign, 12345, 12345)
        self.assertEqual(self.run_generator("/run/first"), {
            "frpc@cloud-a.service": TEMPLATE, "frpc@cloud-b.prod_1.service": TEMPLATE})
        (configs / "cloud-a.toml").rename(configs / "cloud-a.toml.disabled")
        (configs / "cloud-c.toml").write_text("synthetic")
        self.assertEqual(self.run_generator("/run/second"), {
            "frpc@cloud-b.prod_1.service": TEMPLATE, "frpc@cloud-c.service": TEMPLATE})
        permanent = self.root / "etc/systemd/system/multi-user.target.wants"
        self.assertEqual(list(permanent.glob("frpc@*.service")), [])

    @unittest.skipUnless(os.geteuid() == 0, "requires isolated chroot")
    def test_generator_skips_example_insecure_directory_and_missing_client(self):
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / EXAMPLE).is_file())
        (self.root / EXAMPLE.parent).chmod(0o700)
        self.assertEqual(self.run_generator("/run/example-only"), {})
        (self.root / "etc/frp/cloud-a.toml").write_text("synthetic")
        (self.root / "etc/frp").chmod(0o777)
        self.assertEqual(self.run_generator("/run/insecure"), {})
        (self.root / "etc/frp").chmod(0o700)
        (self.root / "usr/local/bin/frpc").unlink()
        self.assertEqual(self.run_generator("/run/no-client"), {})


@unittest.skipUnless(os.geteuid() == 0, "requires private mount and PID namespaces")
class FrpcPersistenceTests(unittest.TestCase):
    def test_configuration_survives_reboot_and_slot_rollback(self):
        fixture = boot_tests.InitTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        (fixture.root / EXAMPLE).write_bytes((UBUNTU / "overlay-anima" / EXAMPLE).read_bytes())
        (fixture.root / "sbin/init").write_text(r'''#!/bin/bash
set -eu
test "$(findmnt -rn -o FSTYPE -M /etc/frp)" = overlay
test "$(stat -c %u:%g:%a /etc/frp)" = 0:0:700
cmp -s /etc/frp/frpc.toml.example /run/anima/root-ro/etc/frp/frpc.toml.example
slot=$(cat /etc/slot-default)
if [ ! -e /etc/frp/cloud-a.toml ]; then
    test "$slot" = A
    test -z "$(find /etc/frp -maxdepth 1 -name '*.toml' -print -quit)"
    (umask 077; echo from-A >/etc/frp/cloud-a.toml)
elif [ "$slot" = B ]; then
    test "$(cat /etc/frp/cloud-a.toml)" = from-A
    echo from-B >/etc/frp/cloud-a.toml
else
    test "$(cat /etc/frp/cloud-a.toml)" = from-B
fi
test "$(stat -c %u:%g:%a /etc/frp/cloud-a.toml)" = 0:0:600
cmp -s /etc/frp/cloud-a.toml /overlay/.anima-persistent/overlays/etc/frp/upper/cloud-a.toml
test ! -e /run/anima/root-ro/etc/frp/cloud-a.toml
sync -f /overlay
echo FRPC_CONFIG_OK
''')
        fixture.write_root_image()
        (fixture.root / "etc/slot-default").write_text("B\n")
        slot_b = fixture.base / "root-b.img"
        boot_tests.run("truncate", "-s", "128M", str(slot_b))
        boot_tests.run("mkfs.ext4", "-q", "-F", "-d", str(fixture.root), str(slot_b))
        boot_tests.run("dd", f"if={slot_b}", f"of={fixture.disk}", "bs=1M",
                       "seek=241", "conv=notrunc,sparse", "status=none")
        digests = [fixture.root_digest(offset) for offset in (1, 241)]
        for partition in (1, 4, 1, 1):
            result = fixture.boot("ro,noload", partition)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("FRPC_CONFIG_OK", result.stdout)
        self.assertEqual([fixture.root_digest(offset) for offset in (1, 241)], digests)


if __name__ == "__main__":
    unittest.main()

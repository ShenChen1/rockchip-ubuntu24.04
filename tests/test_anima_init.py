#!/usr/bin/env python3
"""Run with sudo; all mounts and PID 1 run in private namespaces."""
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "overlay-anima/usr/sbin/anima-init"
CONFIG = Path(__file__).resolve().parents[1] / "overlay-anima/etc/anima/persistent.conf"


def run(*args, **kwargs):
    result = subprocess.run(args, capture_output=True, text=True, **kwargs)
    if result.returncode:
        raise RuntimeError(f"{args[0]} failed: {result.stdout}{result.stderr}")
    return result


def copy_tool(root, name, copied):
    source = Path(shutil.which(name))
    target = root / str(source).lstrip("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    metadata = source.stat()
    key = (metadata.st_dev, metadata.st_ino)
    if key in copied:
        os.link(copied[key], target)
    else:
        shutil.copy2(source, target)
        copied[key] = target
    for library in re.findall(r"(/\S+)", run("ldd", str(source)).stdout):
        dest = root / library.lstrip("/")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(library, dest)


@unittest.skipUnless(os.geteuid() == 0, "requires root for isolated mount tests")
class InitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="anima-init-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        root = self.base / "tree"
        self.root = root
        root.mkdir()
        for name in ("dev", "proc", "sys", "run", "etc", "home", "var/lib",
                     "etc/anima", "etc/NetworkManager/system-connections", "etc/netplan", "etc/ssh", "etc/frp",
                     "var/lib/dpkg", "var/lib/apt", "var/lib/ucf",
                     "overlay", "opt", "usr/sbin", "usr/lib/systemd/system"):
            (root / name).mkdir(parents=True, exist_ok=True)
        for alias in ("bin", "sbin", "lib", "lib64"):
            (root / "usr" / alias).mkdir(exist_ok=True)
            (root / alias).symlink_to("usr/" + alias)
        copied = {}
        for name in ("bash", "mount", "umount", "findmnt", "blockdev", "pivot_root",
                     "mkdir", "rmdir", "chmod", "chown", "awk", "mv", "ln", "sleep", "cat", "readlink",
                     "blkid", "e2fsck", "resize2fs", "find", "rm", "stat", "sync", "grep", "cmp", "cp"):
            copy_tool(root, name, copied)
        (root / "etc/machine-id").write_text("")
        shutil.copytree(SCRIPT.parent, root / "usr/sbin", dirs_exist_ok=True)
        shutil.copy2(CONFIG, root / "etc/anima/persistent.conf")
        shutil.copytree(SCRIPT.parent.parent / "lib/anima", root / "usr/lib/anima")
        shutil.copy2("/usr/bin/busybox", root / "usr/bin/busybox")
        for name in ("NetworkManager", "bluetooth", "alsa", "ntpsec"):
            (root / "var/lib" / name).mkdir(mode=0o700, exist_ok=True)
        (root / "etc/NetworkManager/system-connections").chmod(0o755)
        (root / "etc/netplan").chmod(0o755)
        (root / "etc/fstab").write_text(
            "PARTLABEL=data /opt ext4 defaults 0 2\n")
        (root / "etc/ld.so.cache").write_text("ld-cache-A\n")
        for name in ("etc/slot-default", "etc/deleted-default", "etc/ssh/sshd_config",
                     "etc/NetworkManager/system-connections/deleted-default",
                     "var/lib/dpkg/status"):
            (root / name).write_text("A\n")
        (root / "home").chmod(0o751)
        (root / "sbin/init").write_text(self.checker())
        (root / "sbin/init").chmod(0o755)
        (root / "sbin/check-packages").write_text(self.package_checker())
        (root / "sbin/check-persistent-state").write_text(self.persistent_state_checker())
        self.image = self.base / "root.img"
        run("truncate", "-s", "128M", str(self.image))
        self.disk = self.base / "disk.img"
        run("truncate", "-s", "384M", str(self.disk))
        run("sfdisk", str(self.disk), input=(
            "label: gpt\nstart=2048,size=262144,name=system_a\n"
            "size=196608,name=overlay\nsize=32768,name=data\n"
            "size=262144,name=system_b\n"))
        self.write_root_image()
        self.overlay_tree = self.base / "overlay"
        self.overlay_tree.mkdir()
        (self.overlay_tree / "keep").write_text("persistent\n")
        self.write_overlay_image()
        self.mountpoint = self.base / "root"
        self.mountpoint.mkdir()

    def write_root_image(self):
        run("mkfs.ext4", "-q", "-F", "-d", str(self.root), str(self.image))
        run("dd", "if=" + str(self.image), "of=" + str(self.disk),
            "bs=1M", "seek=1", "conv=notrunc,sparse", "status=none")

    def write_overlay_image(self):
        image = self.base / "overlay.img"
        run("truncate", "-s", "32M", str(image))
        run("mkfs.ext4", "-q", "-F", "-d", str(self.overlay_tree), str(image))
        run("dd", "if=" + str(image), "of=" + str(self.disk),
            "bs=1M", "seek=129", "conv=notrunc", "status=none")

    def root_digest(self, offset=1):
        with self.disk.open("rb") as stream:
            stream.seek(offset * 1024 * 1024)
            return hashlib.sha256(stream.read(128 * 1024 * 1024)).hexdigest()

    def checker(self):
        return r'''#!/bin/bash
set -eu
test "$$" = 1
test "$(findmnt -n -o FSTYPE /)" = overlay
test "$(findmnt -n -o FSTYPE /run)" = tmpfs
test "$(findmnt -rn -o FSTYPE -M /run/anima/overlay)" = ext4
test "$(findmnt -rn -o FSTYPE -M /overlay)" = ext4
test -x /run/initramfs/shutdown
test -x /run/initramfs/bin/busybox
/run/initramfs/bin/busybox sh -ec 'test "$(printf test)" = test'
test "$(findmnt -rn -o FSTYPE -M /run/initramfs)" = tmpfs
test /run/initramfs/overlay-storage -ef /overlay
test "$(stat -f -c %T /overlay/.anima-volatile-root/upper)" = ext2/ext3
test "$(( $(stat -f -c %b /overlay) * $(stat -f -c %S /overlay) ))" -gt "$((64 * 1024 * 1024))"
test "$(cat /overlay/keep)" = persistent
test "$(stat -c %a /overlay/.anima-volatile-root)" = 700
test "$(findmnt -n -o FSTYPE /run/anima/root-ro)" = ext4
test "$(findmnt -n -o FSTYPE /run/anima/init-root)" = ext4
test "$(findmnt -n -o FSTYPE /dev/pts)" = devpts
test ! -d /.anima-oldroot
test "$(findmnt -rn -o FSTYPE -M /etc/fstab)" = tmpfs
test "$(stat -c %d:%i /etc/fstab)" = "$(stat -c %d:%i /run/anima/fstab)"
test -f /run/anima/fstab
test -r /proc/self/mountinfo
test -d /sys/class/block
test -c /dev/null
test ! -e /usr/anima-volatile-test
for unit in systemd-remount-fs.service systemd-fsck-root.service resize-all.service resize-disk.service; do
    test ! -e /run/systemd/system/$unit
    test ! -L /run/systemd/system/$unit
done
awk '$2 == "/" || $2 == "/run" || $2 == "/overlay" || $2 == "/etc" || $2 == "/var/lib" {exit 1}' /etc/fstab
test "$(awk '$2 == "/opt" {n++} END {print n}' /etc/fstab)" = 1
echo temporary > /usr/anima-volatile-test
test "$(cat /overlay/.anima-volatile-root/upper/usr/anima-volatile-test)" = temporary
ln -s /overlay/keep /usr/anima-volatile-link
test ! -e /run/anima/root-ro/usr/anima-volatile-test
if echo forbidden > /run/anima/root-ro/etc/forbidden; then exit 1; fi
if echo forbidden > /run/anima/init-root/etc/forbidden; then exit 1; fi

if findmnt -rn -M /etc; then exit 1; fi
test ! -d /overlay/.anima-persistent/overlays/etc/upper
for path in etc/NetworkManager/system-connections etc/netplan etc/ssh home; do
    test "$(findmnt -rn -o FSTYPE -M "/$path")" = overlay
    test -d "/overlay/.anima-persistent/overlays/$path/upper"
done
for path in etc/NetworkManager/system-connections etc/netplan; do
    test "$(stat -c %u:%g:%a "/$path")" = 0:0:700
done
test "$(stat -c %a /home)" = 751
awk '$2 == "/home" && $4 ~ /noauto/ {n++} END {exit n != 1}' /etc/fstab
test -z "$(awk '$2 == "/" {print}' /etc/fstab)"
case ",$(findmnt -rn -o OPTIONS -M /etc/fstab)," in
    *,ro,*) ;;
    *) exit 1 ;;
esac
machine_id=$(cat /etc/machine-id)
slot=$(cat /etc/slot-default)
test "$(cat /var/lib/dpkg/status)" = "$slot"
test "$(cat /etc/ld.so.cache)" = "ld-cache-$slot"
test "$(cat /etc/ssh/sshd_config)" = "$slot"
test "$(cat /etc/deleted-default)" = "$slot"
test ! -e /etc/temporary-conf
if [ -e /home/shared ]; then
    test "$machine_id" = "$(cat /home/machine-id)"
    test "$(cat /etc/NetworkManager/system-connections/wifi.nmconnection)" = wifi-psk
    test "$(cat /etc/netplan/90-NM.yaml)" = nm-yaml
    test "$(cat /etc/ssh/ssh_host_ed25519_key)" = host-key
    test "$(cat /home/shared)" = account
    test ! -e /etc/NetworkManager/system-connections/deleted-default
    grep -Fx "# slot-$slot" /etc/fstab
else
    test "$slot" = A
    printf '%s\n' "$machine_id" >/home/machine-id
    echo stale-ld-cache >/etc/ld.so.cache
    echo volatile >/etc/temporary-conf
    rm /etc/deleted-default
    echo wifi-psk >/etc/NetworkManager/system-connections/wifi.nmconnection
    echo nm-yaml >/etc/netplan/90-NM.yaml
    echo host-key >/etc/ssh/ssh_host_ed25519_key
    echo account >/home/shared
    rm /etc/NetworkManager/system-connections/deleted-default
    sync -f /overlay
fi
bash /sbin/check-packages
bash /sbin/check-persistent-state
echo "SLOT_$slot"
echo ANIMA_TEST_OK
'''

    def package_checker(self):
        return r'''set -eu
for name in dpkg apt ucf; do
    path=/var/lib/$name
    test "$(findmnt -rn -o FSTYPE -T "$path")" = overlay
    case ",$(findmnt -rn -o OPTIONS -T "$path")," in
        *,rw,*) ;;
        *) exit 1 ;;
    esac
    test ! -e "$path/temporary"
    echo installed > "$path/temporary.new"
    mv "$path/temporary.new" "$path/temporary"
    test "$(cat /overlay/.anima-volatile-root/upper/var/lib/$name/temporary)" = installed
    test ! -e /run/anima/root-ro/var/lib/$name/temporary
    test ! -e /overlay/.anima-persistent/state/var/lib/$name
done
echo changed > /var/lib/dpkg/status.new
mv /var/lib/dpkg/status.new /var/lib/dpkg/status
for unit in apt-daily.timer apt-daily.service apt-daily-upgrade.timer apt-daily-upgrade.service; do
    test "$(readlink /run/systemd/system/$unit)" = /dev/null
done
sync -f /overlay
'''

    def persistent_state_checker(self):
        return r'''set -eu
if findmnt -rn -M /etc/machine-id; then exit 1; fi
test "$(stat -c %u:%g:%a /etc/machine-id)" = 0:0:444
cmp -s /etc/machine-id /overlay/.anima-persistent/state/etc/machine-id
cmp -s /etc/machine-id /overlay/.anima-volatile-root/upper/etc/machine-id
machine_id=$(cat /etc/machine-id)
[[ "$machine_id" =~ ^[0-9a-f]{32}$ ]]
test "$(stat -c %s /etc/machine-id)" = 33
if findmnt -rn -M /var/lib; then exit 1; fi
test ! -e /run/anima/persistent-var-lib
test ! -e /overlay/.anima-persistent/overlays/var-lib
test ! -e /var/lib/shared
echo temporary >/var/lib/shared
for name in NetworkManager bluetooth alsa ntpsec; do
    test "$(findmnt -rn -o FSTYPE -M /var/lib/$name)" = ext4
    test "$(stat -c %d:%i /var/lib/$name)" = "$(stat -c %d:%i /overlay/.anima-persistent/state/var/lib/$name)"
    test "$(stat -c %a /var/lib/$name)" = 700
    if [ -e /home/state-initialized ]; then
        test "$(cat /var/lib/$name/shared)" = state
    else
        echo state >/var/lib/$name/shared
    fi
done
test "$(stat -c %u:%g:%a /var/lib/systemd/random-seed)" = 0:0:600
test "$(stat -c %d:%i /var/lib/systemd/random-seed)" = "$(stat -c %d:%i /overlay/.anima-persistent/state/var/lib/systemd/random-seed)"
test ! -e /var/lib/systemd/temporary
echo temporary >/var/lib/systemd/temporary
if [ -e /home/state-initialized ]; then
    test "$(cat /var/lib/systemd/random-seed)" = test-seed
else
    echo test-seed >/var/lib/systemd/random-seed
    echo initialized >/home/state-initialized
fi
sync -f /overlay
'''

    def boot(self, options, partition=1, timeout=4):
        loop = run("losetup", "--find", "--show", "--partscan", str(self.disk)).stdout.strip()
        try:
            # BLKROSET may survive loop-device reuse across independent tests.
            run("blockdev", "--setrw", loop)
            for _ in range(50):
                if all(Path(loop + "p" + str(i)).exists() for i in (1, 2, 3, 4)):
                    break
                time.sleep(0.1)
            else:
                self.fail("test GPT partitions did not appear")
            device = loop + "p" + str(partition)
            run("blockdev", "--setrw", device)
            command = r'''
set -eu
mount --make-rprivate /
mount -t ext4 -o "$3" "$1" "$2"
mount --bind /dev "$2/dev"
mount -t devpts -o newinstance devpts "$2/dev/pts"
exec chroot "$2" /sbin/anima-init
'''
            return subprocess.run(
                ["timeout", "-k", "1", str(timeout), "unshare", "--mount", "--pid",
                 "--fork", "--kill-child", "bash", "-c", command, "test",
                 device, str(self.mountpoint), options],
                capture_output=True, text=True)
        finally:
            run("losetup", "--detach", loop)

    def test_switch_root_and_discard_writes(self):
        digest = self.root_digest()
        second = self.base / "root-b.img"
        (self.root / "etc/ld.so.cache").write_text("ld-cache-B\n")
        for name in ("etc/slot-default", "etc/deleted-default", "etc/ssh/sshd_config",
                     "etc/NetworkManager/system-connections/deleted-default",
                     "var/lib/dpkg/status"):
            (self.root / name).write_text("B\n")
        fstab = self.root / "etc/fstab"
        fstab.write_text(fstab.read_text() + "# slot-B\n")
        run("truncate", "-s", "128M", str(second))
        run("mkfs.ext4", "-q", "-F", "-d", str(self.root), str(second))
        run("dd", "if=" + str(second), "of=" + str(self.disk),
            "bs=1M", "seek=241", "conv=notrunc,sparse", "status=none")
        digest_b = self.root_digest(241)
        for part, slot in ((1, "A"), (4, "B"), (4, "B")):
            result = self.boot("ro,noload", part)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("ANIMA_TEST_OK", result.stdout)
            self.assertIn("SLOT_" + slot, result.stdout)
            self.assertEqual(self.root_digest(), digest)
            self.assertEqual(self.root_digest(241), digest_b)

    def test_resume_empty_persistent_layout(self):
        state = self.overlay_tree / ".anima-persistent"
        state.mkdir(mode=0o700)
        (state / "layout-v1").mkdir(mode=0o700)
        (state / "overlays").mkdir(mode=0o700)
        self.write_overlay_image()
        result = self.boot("ro,noload")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ANIMA_TEST_OK", result.stdout)

    def test_manual_apt_install_upgrade_and_reset(self):
        copied = {}
        for tool in ("apt-get", "dpkg", "dpkg-deb", "dpkg-query", "dpkg-split",
                     "tar", "gzip", "sh", "/usr/lib/apt/methods/file",
                     "/usr/lib/apt/methods/store"):
            copy_tool(self.root, tool, copied)
        for directory in ("tmp", "var/cache/apt/archives/partial", "var/log/apt",
                          "var/lib/dpkg/updates", "etc/apt/apt.conf.d",
                          "etc/apt/sources.list.d"):
            (self.root / directory).mkdir(parents=True, exist_ok=True)
        (self.root / "etc/passwd").write_text("root:x:0:0:root:/root:/bin/sh\n")
        (self.root / "etc/group").write_text("root:x:0:\n")
        (self.root / "var/lib/dpkg/status").write_text("")
        shutil.copytree("/usr/share/dpkg", self.root / "usr/share/dpkg")
        package = self.base / "package"
        (package / "DEBIAN").mkdir(parents=True)
        (package / "usr/share/anima-probe").mkdir(parents=True)
        for version in ("1", "2"):
            (package / "DEBIAN/control").write_text(
                f"Package: anima-probe\nVersion: {version}\nArchitecture: all\n"
                "Maintainer: Test <test@example.invalid>\nDescription: local test\n")
            (package / "usr/share/anima-probe/version").write_text(version + "\n")
            run("dpkg-deb", "--build", "--root-owner-group", "-Zgzip", str(package),
                str(self.root / f"anima-probe-{version}.deb"))
        (self.root / "sbin/init").write_text(r'''#!/bin/bash
set -eu
test ! -e /usr/share/anima-probe/version
if dpkg-query -W anima-probe; then exit 1; fi
for version in 1 2; do
    apt-get -o APT::Sandbox::User=root -o Dpkg::Options::=--force-bad-path \
        install -y /anima-probe-$version.deb
    test "$(dpkg-query -W -f='${Version}' anima-probe)" = "$version"
    test "$(cat /usr/share/anima-probe/version)" = "$version"
done
test ! -e /run/anima/root-ro/usr/share/anima-probe/version
sync -f /overlay
echo ANIMA_APT_OK
''')
        self.write_root_image()
        digest = self.root_digest()
        for _ in range(2):
            result = self.boot("ro,noload", timeout=15)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("ANIMA_APT_OK", result.stdout)
            self.assertEqual(self.root_digest(), digest)

    def existing_persistent_layout(self):
        state = self.overlay_tree / ".anima-persistent"
        state.mkdir(mode=0o700)
        for name in ("overlays",):
            (state / name).mkdir(mode=0o700)
        (state / "overlays/etc").mkdir(mode=0o700)
        (state / "overlays/etc/NetworkManager").mkdir(mode=0o700)
        for name in ("etc/NetworkManager/system-connections", "etc/netplan", "etc/ssh", "home"):
            layer = state / "overlays" / name
            layer.mkdir(mode=0o700)
            (layer / "upper").mkdir(mode=0o755)
            (layer / "work").mkdir(mode=0o700)
        (state / "state").mkdir(mode=0o700)
        for parent in ("etc", "var", "var/lib"):
            (state / "state" / parent).mkdir(mode=0o700)
        for name in ("bluetooth", "alsa", "ntpsec", "systemd"):
            (state / "state/var/lib" / name).mkdir(mode=0o700)
        (state / "state/var/lib/systemd/random-seed").touch(mode=0o600)
        machine_id = state / "state/etc/machine-id"
        machine_id.write_text("0123456789abcdef0123456789abcdef\n")
        machine_id.chmod(0o444)
        return state / "state"

    def test_reject_invalid_machine_id(self):
        for kind in ("symlink", "content"):
            with self.subTest(kind=kind):
                overlay_dir = self.overlay_tree / ".anima-persistent"
                if overlay_dir.exists():
                    shutil.rmtree(overlay_dir)
                upper = self.existing_persistent_layout()
                (upper / "var/lib/NetworkManager").mkdir(mode=0o700)
                machine_id = upper / "etc/machine-id"
                machine_id.unlink()
                if kind == "symlink":
                    machine_id.symlink_to("/overlay/keep")
                else:
                    machine_id.write_text("not-a-valid-machine-id\n")
                    machine_id.chmod(0o444)
                self.write_overlay_image()
                result = self.boot("ro,noload")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("machine-id", result.stderr)
                self.assertNotIn("ANIMA_TEST_OK", result.stdout)
                self.assertEqual(self.overlay_file("/keep"), "persistent\n")

    def test_reject_symlink_in_selected_state(self):
        upper = self.existing_persistent_layout()
        (upper / "var/lib/NetworkManager").symlink_to("/home")
        self.write_overlay_image()
        result = self.boot("ro,noload")
        self.assertIn("invalid persistent directory", result.stderr)
        self.assertNotIn("ANIMA_TEST_OK", result.stdout)
        self.assertEqual(self.overlay_file("/keep"), "persistent\n")

    def test_reject_symlink_random_seed(self):
        upper = self.existing_persistent_layout()
        (upper / "var/lib/NetworkManager").mkdir(mode=0o700)
        seed = upper / "var/lib/systemd/random-seed"
        seed.unlink()
        seed.symlink_to("/overlay/keep")
        self.write_overlay_image()
        result = self.boot("ro,noload")
        self.assertIn("invalid random seed", result.stderr)
        self.assertNotIn("ANIMA_TEST_OK", result.stdout)
        self.assertEqual(self.overlay_file("/keep"), "persistent\n")

    def test_reject_missing_shutdown_busybox(self):
        (self.root / "usr/bin/busybox").unlink()
        self.write_root_image()
        result = self.boot("ro,noload")
        self.assertIn("missing shutdown BusyBox", result.stderr)
        self.assertNotIn("ANIMA_TEST_OK", result.stdout)

    def test_reject_missing_overlay_partition(self):
        run("sfdisk", "--part-label", str(self.disk), "2", "other")
        result = self.boot("ro,noload")
        self.assertIn("expected one overlay partition on root disk", result.stderr)
        self.assertNotIn("ANIMA_TEST_OK", result.stdout)

    def test_reject_cache_symlink(self):
        (self.overlay_tree / ".anima-volatile-root").symlink_to("/")
        self.write_overlay_image()
        result = self.boot("ro,noload")
        self.assertIn("invalid volatile directory", result.stderr)
        self.assertNotIn("ANIMA_TEST_OK", result.stdout)
        self.assertEqual(self.overlay_file("/keep"), "persistent\n")

    def test_reject_unknown_cache_contents(self):
        cache = self.overlay_tree / ".anima-volatile-root"
        cache.mkdir()
        (cache / "important").write_text("preserve\n")
        self.write_overlay_image()
        result = self.boot("ro,noload")
        self.assertIn("unrecognized volatile directory", result.stderr)
        self.assertNotIn("ANIMA_TEST_OK", result.stdout)
        self.assertEqual(self.overlay_file("/.anima-volatile-root/important"), "preserve\n")

    def overlay_file(self, path):
        image = self.base / "overlay-after.img"
        run("dd", "if=" + str(self.disk), "of=" + str(image),
            "bs=1M", "skip=129", "count=96", "status=none")
        return run("debugfs", "-R", "cat " + path, str(image)).stdout

    def test_reject_duplicate_overlay_partitions(self):
        run("sfdisk", "--part-label", str(self.disk), "3", "overlay")
        result = self.boot("ro,noload")
        self.assertIn("expected one overlay partition on root disk", result.stderr)
        self.assertNotIn("ANIMA_TEST_OK", result.stdout)

    def test_reject_writable_root(self):
        result = self.boot("rw")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("root must already be read-only", result.stderr)
        self.assertNotIn("ANIMA_TEST_OK", result.stdout)

    def test_reject_journal_replay_enabled(self):
        result = self.boot("ro")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("root must use noload", result.stderr)
        self.assertNotIn("ANIMA_TEST_OK", result.stdout)


if __name__ == "__main__":
    unittest.main()

"""存储容量统计口径回归测试（Issue：应用中心反馈「储存空间不准确」）。

覆盖 collect_disks() 的去重：
- btrfs 子卷（/vol1 与 /vol1/1000 同 fsid）只算一次；
- ZFS 不提供 fsid 时，同一池的 dataset 挂载按池名归一，只算一次；
- 两块独立的盘（/ 与 /home）不能被误合并。
"""
import unittest
from unittest import mock

from fnm_support import load_server

GB = 10 ** 9


def _m(mount, device, fs, opts="rw"):
    return {"mount": mount, "device": device, "fs": fs, "opts": opts.split(",")}


def _u(gb, used_gb, fsid):
    return {"total": gb * GB, "used": used_gb * GB, "free": (gb - used_gb) * GB,
            "percent": round(used_gb / gb * 100, 1), "fsid": fsid}


class CollectDisksDedupTest(unittest.TestCase):
    def setUp(self):
        self.srv = load_server()
        self._orig = (self.srv.read_mounts, self.srv.disk_usage,
                      self.srv.disk_power_states, self.srv.mount_on_standby)

    def tearDown(self):
        (self.srv.read_mounts, self.srv.disk_usage,
         self.srv.disk_power_states, self.srv.mount_on_standby) = self._orig

    def _run(self, mounts, usage):
        self.srv.read_mounts = lambda: mounts
        self.srv.disk_usage = lambda mp: usage[mp]
        self.srv.disk_power_states = lambda force=False: {}
        self.srv.mount_on_standby = lambda mp, st=None: False
        return self.srv.collect_disks()

    def test_btrfs_subvolume_counted_once(self):
        u = _u(1000, 400, 111)
        disks = self._run(
            [_m("/vol1", "/dev/mapper/trim_a-0", "btrfs"),
             _m("/vol1/1000", "/dev/mapper/trim_a-0", "btrfs"),
             _m("/vol2", "/dev/mapper/trim_b-0", "ext4")],
            {"/vol1": u, "/vol1/1000": u, "/vol2": _u(512, 200, 222)})
        self.assertEqual([d["mount"] for d in disks], ["/vol1", "/vol2"])

    def test_zfs_datasets_counted_once(self):
        u = _u(1000, 400, 0)
        disks = self._run(
            [_m("/vol3", "trim_pool", "zfs"),
             _m("/vol3/1000", "trim_pool/home", "zfs")],
            {"/vol3": u, "/vol3/1000": u})
        self.assertEqual([d["mount"] for d in disks], ["/vol3"])

    def test_separate_disks_not_merged(self):
        disks = self._run(
            [_m("/", "/dev/sda1", "ext4"), _m("/home", "/dev/sdb1", "ext4")],
            {"/": _u(1000, 400, 1), "/home": _u(1000, 100, 2)})
        self.assertEqual([d["mount"] for d in disks], ["/", "/home"])

    def test_small_and_pseudo_mounts_skipped(self):
        disks = self._run(
            [_m("/tmp", "tmpfs", "tmpfs"),
             _m("/boot/efi", "/dev/sda1", "vfat"),
             _m("/mnt/tiny", "/dev/sdb1", "ext4"),
             _m("/vol1", "/dev/mapper/trim_a-0", "btrfs")],
            {"/mnt/tiny": _u(0.1, 0, 7), "/vol1": _u(1000, 400, 111)})
        self.assertEqual([d["mount"] for d in disks], ["/vol1"])


class DiskPowerProbeTest(unittest.TestCase):
    """issue #69：非 root 权限不足 / USB 桥误报时不能把活动盘判成 standby。"""

    SMARTCTL = "/usr/sbin/smartctl"
    HDPARM = "/usr/sbin/hdparm"

    def setUp(self):
        self.srv = load_server()
        self.srv._DISK_TOOLS_CACHE.clear()

    def tearDown(self):
        self.srv._DISK_TOOLS_CACHE.clear()

    def _probe(self, returns, tools):
        calls = []

        def fake_run(cmd, timeout=10):
            calls.append(cmd[0])
            for prefix, val in returns:
                if cmd[0] == prefix:
                    return val
            return ("", -1)

        with mock.patch.object(self.srv.shutil, "which", side_effect=lambda n: tools.get(n)), \
                mock.patch.object(self.srv, "run_cmd", side_effect=fake_run):
            res = self.srv._probe_disk_power_state("sdb")
        return res, calls

    def test_active_even_with_nonzero_rc(self):
        res, calls = self._probe(
            [(self.SMARTCTL, ("Model Family: Seagate\nPower mode is: ACTIVE or IDLE\n", 4))],
            {"smartctl": self.SMARTCTL, "hdparm": self.HDPARM})
        self.assertEqual(res, "active/idle")
        self.assertEqual(calls, [self.SMARTCTL])

    def test_permission_denied_does_not_fall_back_to_hdparm(self):
        # 非 root 打开失败 + hdparm 在 USB 硬盘盒上误报 standby，必须判 unknown
        res, calls = self._probe(
            [(self.SMARTCTL, ("Smartctl open device: /dev/sdb failed: Permission denied\n", 2)),
             (self.HDPARM, ("/dev/sdb:\n drive state is:  standby\n", 0))],
            {"smartctl": self.SMARTCTL, "hdparm": self.HDPARM})
        self.assertEqual(res, "unknown")
        self.assertNotIn(self.HDPARM, calls)

    def test_explicit_standby(self):
        res, _ = self._probe(
            [(self.SMARTCTL, ("Device is in STANDBY mode, exit(2)\n", 2))],
            {"smartctl": self.SMARTCTL})
        self.assertEqual(res, "standby")

    def test_hdparm_only_when_smartctl_missing(self):
        res, _ = self._probe(
            [(self.HDPARM, ("/dev/sdb:\n drive state is:  active/idle\n", 0))],
            {"hdparm": self.HDPARM})
        self.assertEqual(res, "active/idle")
        res, _ = self._probe(
            [(self.HDPARM, ("/dev/sdb:\n drive state is:  standby\n", 0))],
            {"hdparm": self.HDPARM})
        self.assertEqual(res, "standby")

    def test_hdparm_sg_io_false_standby_ignored(self):
        res, _ = self._probe(
            [(self.HDPARM, ("/dev/sdb:\n SG_IO: bad/missing sense data\n"
                            " drive state is:  standby\n", 0))],
            {"hdparm": self.HDPARM})
        self.assertEqual(res, "unknown")


if __name__ == "__main__":
    unittest.main()

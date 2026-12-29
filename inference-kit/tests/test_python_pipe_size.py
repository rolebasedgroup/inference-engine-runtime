import inspect
import multiprocessing.popen_spawn_posix as psp
import os
import threading
import unittest
from unittest import mock

from inference_kit import registry
from inference_kit.features import python_pipe_size as pps


def ctx():
    return registry.Context(engine="sglang", argv=(), env={})


def ctx_env(env):
    return registry.Context(engine="sglang", argv=(), env=env)


class PatchScaffold(unittest.TestCase):
    """_install replaces module globals; every test restores them."""

    def setUp(self):
        self.launch = psp.Popen._launch
        self.pipe = os.pipe
        self.addCleanup(self._restore)

    def _restore(self):
        psp.Popen._launch = self.launch
        os.pipe = self.pipe
        # A failed threaded test can leave an in-flight launch unjoined;
        # a leaked depth would stop the next test's swaps from firing.
        pps._swap_depth = 0


class TestApply(PatchScaffold):
    def test_probe_failure_is_reported_not_applied(self):
        def refuse(fd, size):
            raise OSError(1, "Operation not permitted")

        with mock.patch.object(pps, "_enlarge", refuse):
            result = pps.apply(ctx())

        self.assertFalse(result.applied)
        self.assertIn("cannot set pipe capacity", result.note)
        self.assertIsNone(getattr(psp.Popen._launch, "_ik_pipe_size", None))

    def test_apply_is_idempotent(self):
        with mock.patch.object(pps, "_probe", return_value=(pps.PIPE_SIZE, None)):
            first = pps.apply(ctx())
            second = pps.apply(ctx())

        self.assertTrue(first.applied)
        self.assertTrue(second.applied)
        self.assertIn("already applied", second.note)

    def test_apply_reports_the_enlarged_capacity(self):
        with mock.patch.object(pps, "_probe", return_value=(65536, None)):
            result = pps.apply(ctx())

        self.assertTrue(result.applied)
        self.assertIn("65536 bytes", result.note)

    def test_apply_is_registered_for_sglang_level_1(self):
        from inference_kit import features  # noqa: F401 (registers on import)

        feature = registry._REGISTRY["python_pipe_size"]
        self.assertEqual(feature.level, 1)
        self.assertEqual(feature.switch, "IK_PYTHON_PIPE_SIZE")
        self.assertIn("sglang", feature.engines)


class TestInstall(PatchScaffold):
    def test_enlarges_the_write_end_during_launch(self):
        seen = []

        def fake_launch(self, process_obj):
            read_fd, write_fd = os.pipe()
            seen.append((read_fd, write_fd))
            return "done"

        psp.Popen._launch = fake_launch
        enlarged = []
        with mock.patch.object(pps, "_enlarge", lambda fd, size: enlarged.append((fd, size))):
            pps._install(pps.PIPE_SIZE)
            # Launched inside the mock: enlarged_pipe resolves _enlarge from
            # module globals at call time, so the seam must still be patched
            # when the wrapper actually runs (macOS lacks F_SETPIPE_SZ).
            psp.Popen._launch(None, object())  # run the wrapper around fake_launch

        _read_fd, write_fd = seen[0]
        self.assertEqual(enlarged, [(write_fd, pps.PIPE_SIZE)])
        self.assertIs(os.pipe, self.pipe)  # restored after _launch returns


class TestOsPipeAttributeAccess(unittest.TestCase):
    """The swap reaches ``_launch`` only through attribute access on ``os``.

    ``_install`` rebinds ``os.pipe``. A module that early-bound it with
    ``from os import pipe`` holds its own reference and keeps calling the
    original: every launch would silently get an un-enlarged pipe.
    """

    def test_spawn_module_does_not_early_bind_pipe(self):
        self.assertFalse(
            hasattr(psp, "pipe"),
            "multiprocessing.popen_spawn_posix early-binds os.pipe; the swap "
            "no longer reaches Popen._launch",
        )

    def test_launch_creates_its_pipes_through_the_os_module(self):
        try:
            source = inspect.getsource(psp.Popen._launch)
        except (OSError, TypeError):
            self.skipTest("Popen._launch source unavailable (compiled stdlib)")
        self.assertIn(
            "os.pipe(",
            source,
            "_launch no longer calls os.pipe(); the swap would enlarge nothing",
        )


class TestConcurrentLaunch(PatchScaffold):
    def test_overlapping_launches_both_get_enlarged_pipes(self):
        # A returns from its wrapper while B is still inside original_launch.
        # If A's finally restores os.pipe at that moment, B's pipe comes from
        # the un-enlarged original — the feature silently fails for B.
        b_inside = threading.Event()
        a_exited = threading.Event()
        enlarged = []

        def fake_launch(self, process_obj):
            if process_obj == "A":
                b_inside.wait(timeout=10)
            else:
                b_inside.set()
                a_exited.wait(timeout=10)
            read_fd, write_fd = os.pipe()
            os.close(read_fd)
            os.close(write_fd)
            return "done"

        psp.Popen._launch = fake_launch

        def run(tag):
            psp.Popen._launch(None, tag)

        with mock.patch.object(pps, "_enlarge", lambda fd, size: enlarged.append((fd, size))):
            pps._install(pps.PIPE_SIZE)
            threads = [threading.Thread(target=run, args=(tag,), daemon=True) for tag in ("A", "B")]
            for thread in threads:
                thread.start()
            threads[0].join(timeout=10)  # A's wrapper fully returned
            a_exited.set()
            threads[1].join(timeout=10)

        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(
            len(enlarged),
            2,
            "a launch overlapping another must not silently get an un-enlarged pipe",
        )
        self.assertIs(os.pipe, self.pipe)


class TestProbeCleanup(unittest.TestCase):
    def test_write_fd_is_closed_when_read_close_raises(self):
        real_pipe = os.pipe
        real_close = os.close
        created = []
        really_closed = []

        def tracking_pipe():
            fds = real_pipe()
            created.extend(fds)
            return fds

        def close_failing_on_read(fd):
            if fd == created[0]:
                raise OSError("read end close failed")
            really_closed.append(fd)
            real_close(fd)

        with (
            mock.patch.object(os, "pipe", tracking_pipe),
            mock.patch.object(os, "close", close_failing_on_read),
            mock.patch.object(pps, "_enlarge", lambda fd, size: None),
            mock.patch.object(pps, "_capacity", lambda fd: 65536),
            self.assertRaises(OSError),
        ):
            pps._probe(pps.PIPE_SIZE)

        self.assertIn(
            created[1],
            really_closed,
            "write end must be closed even when the read end's close raises",
        )


class TestParseSize(unittest.TestCase):
    def test_accepts_plain_bytes_and_k_m_suffixes(self):
        valid = {
            "65536": 65536,
            "131072": 131072,
            "64k": 65536,
            "64K": 65536,
            "1m": 1048576,
            "2M": 2097152,
            " 128k ": 131072,
        }
        for raw, expected in valid.items():
            with self.subTest(raw=raw):
                self.assertEqual(pps._parse_size(raw), expected)

    def test_rejects_non_positive_or_malformed_values(self):
        for raw in ["abc", "0", "-5", "64.5", "", "1g", "6k4", "k", "m 1"]:
            with self.subTest(raw=raw):
                self.assertIsNone(pps._parse_size(raw))


class TestConfiguredSize(PatchScaffold):
    def test_apply_uses_the_configured_size(self):
        with mock.patch.object(pps, "_probe", return_value=(131072, None)):
            result = pps.apply(ctx_env({"IK_PYTHON_PIPE_SIZE_BYTES": "131072"}))

        self.assertTrue(result.applied)
        self.assertEqual(result.warnings, ())
        self.assertEqual(getattr(psp.Popen._launch, "_ik_pipe_size", None), 131072)
        self.assertIn("131072 bytes", result.note)

    def test_suffix_value_takes_effect(self):
        with mock.patch.object(pps, "_probe", return_value=(65536, None)):
            result = pps.apply(ctx_env({"IK_PYTHON_PIPE_SIZE_BYTES": "64k"}))

        self.assertTrue(result.applied)
        self.assertEqual(getattr(psp.Popen._launch, "_ik_pipe_size", None), 65536)

    def test_invalid_value_falls_back_to_default_with_a_warning(self):
        with mock.patch.object(pps, "_probe", return_value=(65536, None)):
            result = pps.apply(ctx_env({"IK_PYTHON_PIPE_SIZE_BYTES": "abc"}))

        self.assertTrue(result.applied)
        self.assertEqual(getattr(psp.Popen._launch, "_ik_pipe_size", None), 65536)
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("IK_PYTHON_PIPE_SIZE_BYTES", result.warnings[0])
        self.assertIn("'abc'", result.warnings[0])
        self.assertIn("65536", result.warnings[0])

    def test_absent_value_keeps_the_default(self):
        with mock.patch.object(pps, "_probe", return_value=(65536, None)):
            result = pps.apply(ctx())

        self.assertTrue(result.applied)
        self.assertEqual(result.warnings, ())
        self.assertEqual(getattr(psp.Popen._launch, "_ik_pipe_size", None), 65536)

    def test_idempotent_for_the_same_configured_size(self):
        env = {"IK_PYTHON_PIPE_SIZE_BYTES": "131072"}
        with mock.patch.object(pps, "_probe", return_value=(131072, None)):
            first = pps.apply(ctx_env(env))
            second = pps.apply(ctx_env(env))

        self.assertTrue(first.applied)
        self.assertIn("already applied", second.note)
        self.assertEqual(getattr(psp.Popen._launch, "_ik_pipe_size", None), 131072)

    def test_changing_the_size_reinstalls_with_the_new_value(self):
        with mock.patch.object(pps, "_probe", return_value=(131072, None)):
            pps.apply(ctx_env({"IK_PYTHON_PIPE_SIZE_BYTES": "131072"}))
        with mock.patch.object(pps, "_probe", return_value=(65536, None)):
            pps.apply(ctx_env({"IK_PYTHON_PIPE_SIZE_BYTES": "65536"}))

        self.assertEqual(getattr(psp.Popen._launch, "_ik_pipe_size", None), 65536)


class TestReinstall(PatchScaffold):
    def test_reinstall_strips_the_previous_wrapper(self):
        def fake_launch(self, process_obj):
            return "original"

        psp.Popen._launch = fake_launch
        pps._install(65536)
        pps._install(131072)

        self.assertEqual(psp.Popen._launch._ik_pipe_size, 131072)
        self.assertIs(psp.Popen._launch._ik_original_launch, fake_launch)

    def test_reinstalled_wrapper_enlarges_to_the_new_size_once(self):
        seen = []

        def fake_launch(self, process_obj):
            _read_fd, write_fd = os.pipe()
            seen.append(write_fd)
            return "done"

        psp.Popen._launch = fake_launch
        enlarged = []
        with mock.patch.object(pps, "_enlarge", lambda fd, size: enlarged.append((fd, size))):
            pps._install(65536)
            pps._install(131072)
            psp.Popen._launch(None, object())

        self.assertEqual([size for _, size in enlarged], [131072])


class TestReinstallMidFlight(PatchScaffold):
    def test_reinstall_inside_an_open_launch_window(self):
        # _install while another thread sits inside the swap window: the
        # new wrapper must still restore the true os.pipe, not capture the
        # enlarged_pipe currently swapped in and leave it there forever.
        inside = threading.Event()
        release = threading.Event()
        enlarged = []

        def blocking_launch(self, process_obj):
            if process_obj == "A":
                inside.set()
                release.wait(timeout=10)
            read_fd, write_fd = os.pipe()
            os.close(read_fd)
            os.close(write_fd)
            return "done"

        psp.Popen._launch = blocking_launch
        with mock.patch.object(pps, "_enlarge", lambda fd, size: enlarged.append((fd, size))):
            pps._install(65536)
            thread = threading.Thread(target=lambda: psp.Popen._launch(None, "A"), daemon=True)
            thread.start()
            self.assertTrue(inside.wait(timeout=10))
            pps._install(131072)  # reinstall while A's window is open
            release.set()
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())

            psp.Popen._launch(None, "B")  # one launch under the new wrapper

        # Exactly one enlargement per launch: a poisoned capture also nests
        # the old enlarged_pipe inside the new one (three enlargements).
        self.assertEqual([size for _, size in enlarged], [65536, 131072])
        self.assertIs(os.pipe, self.pipe)


class TestForkSafety(PatchScaffold):
    def test_fork_child_resets_swap_state(self):
        # A bare fork (e.g. a DataLoader worker) can land inside the swap
        # window: the child inherits a lock held by a parent thread that no
        # longer exists. It must come out with the at-rest state instead.
        pps._install(pps.PIPE_SIZE)

        def sentinel_pipe():
            return -1, -1

        self.assertTrue(pps._swap_lock.acquire())
        pps._swap_depth = 1
        os.pipe = sentinel_pipe
        self.addCleanup(self._release_parent_state)

        pid = os.fork()
        if pid == 0:
            lock_ok = pps._swap_lock.acquire(timeout=1)
            clean = lock_ok and pps._swap_depth == 0 and os.pipe is self.pipe
            os._exit(0 if clean else 1)

        _, status = os.waitpid(pid, 0)
        self.assertEqual(os.WEXITSTATUS(status), 0)

    def _release_parent_state(self):
        pps._swap_depth = 0
        pps._swap_lock.release()


if __name__ == "__main__":
    unittest.main()

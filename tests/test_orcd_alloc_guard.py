"""Tests for the ORCD allocation guard and node-health parsing (no GPU or cluster needed)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "orcd-remote" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import orcd_alloc_guard as guard  # noqa: E402
import orcd_submit as submit  # noqa: E402

SMI_2 = (
    "GPU 0: NVIDIA H100 80GB HBM3 (UUID: GPU-aaaa1111-2222-3333-4444-555566667777)\n"
    "GPU 1: NVIDIA H100 80GB HBM3 (UUID: GPU-bbbb1111-2222-3333-4444-555566667777)\n"
)


def run_check(**over):
    base = dict(alloc=2, alloc_src="SLURM_GPUS_ON_NODE", visible_env=2, smi=guard.parse_smi_list(SMI_2),
                apps=[], foreign_pids=set(), cgroup_path="/system.slice/slurmstepd.scope/job_77/step_batch",
                job_id="77", devices_list=None)
    base.update(over)
    return guard.check(**base)


class GuardParsingTests(unittest.TestCase):
    def test_smi_list_counts_devices_and_extracts_uuids(self) -> None:
        self.assertEqual(len(guard.parse_smi_list(SMI_2)), 2)
        self.assertTrue(guard.parse_smi_list(SMI_2)[0].startswith("GPU-aaaa"))
        self.assertEqual(guard.parse_smi_list("No devices were found\n"), [])

    def test_compute_apps(self) -> None:
        apps = guard.parse_compute_apps("4242, GPU-aaaa, python\n99, GPU-bbbb, /usr/bin/x y\n")
        self.assertEqual(apps[0], {"gpu": "GPU-aaaa", "pid": 4242, "name": "python"})
        self.assertEqual(len(apps), 2)
        self.assertEqual(guard.parse_compute_apps(""), [])

    def test_alloc_sources(self) -> None:
        self.assertEqual(guard.parse_alloc({"SLURM_GPUS_ON_NODE": "2"}), (2, "SLURM_GPUS_ON_NODE"))
        self.assertEqual(guard.parse_alloc({"SLURM_GPUS_ON_NODE": "gpu:h100:4"})[0], 4)
        self.assertEqual(guard.parse_alloc({"SLURM_JOB_GPUS": "0,3"}), (2, "SLURM_JOB_GPUS"))
        self.assertEqual(guard.parse_alloc({}), (None, ""))

    def test_visible(self) -> None:
        self.assertEqual(guard.parse_visible({"CUDA_VISIBLE_DEVICES": "0,1"}), 2)
        self.assertEqual(guard.parse_visible({"CUDA_VISIBLE_DEVICES": "GPU-a,GPU-b,GPU-c"}), 3)
        self.assertEqual(guard.parse_visible({"CUDA_VISIBLE_DEVICES": "NoDevFiles"}), 0)
        self.assertIsNone(guard.parse_visible({}))

    def test_cgroup_path_v2_and_v1(self) -> None:
        self.assertEqual(guard.parse_cgroup_path("0::/a/job_5/step_0\n"), "/a/job_5/step_0")
        v1 = "12:devices:/slurm/uid_1/job_5/step_0\n1:name=systemd:/x\n"
        self.assertEqual(guard.parse_cgroup_path(v1), "/slurm/uid_1/job_5/step_0")

    def test_cgroup_path_hybrid_prefers_v1_devices(self) -> None:
        # Hybrid host after a cgroup2 is mounted (e.g. an eBPF agent): the unified line is "0::/" and holds no
        # controllers, while the v1 devices controller has the job's cgroup.
        hybrid_root = ("7:devices:/slurm/uid_1/job_5/step_batch/task_0\n"
                       "1:name=systemd:/system.slice/slurmd.service\n0::/\n")
        self.assertEqual(guard.parse_cgroup_path(hybrid_root), "/slurm/uid_1/job_5/step_batch/task_0")
        hybrid_systemd = "7:devices:/slurm/uid_1/job_5/step_0\n0::/system.slice/slurmd.service\n"
        self.assertEqual(guard.parse_cgroup_path(hybrid_systemd), "/slurm/uid_1/job_5/step_0")

    def test_cgroup_path_hybrid_unconfined_needs_the_count_fallback(self) -> None:
        # No v1 devices confinement (devices:/) on a hybrid host: the path reads "/" and only the count
        # fallback can accept the job; seeing more GPUs than allocated still fails.
        path = guard.parse_cgroup_path("7:devices:/\n0::/\n")
        self.assertEqual(path, "/")
        self.assertEqual(guard.cgroup_route(path), "namespace-fallback")
        one = guard.parse_smi_list(SMI_2.splitlines()[0] + "\n")
        self.assertEqual(run_check(alloc=1, visible_env=1, smi=one, cgroup_path=path, job_id="5"), [])
        problems = run_check(alloc=1, visible_env=1, smi=guard.parse_smi_list(SMI_2), cgroup_path=path, job_id="5")
        self.assertTrue(problems)

    def test_cgroup_path_hybrid_confined_passes_check(self) -> None:
        path = guard.parse_cgroup_path("7:devices:/slurm/uid_1/job_5/step_batch/task_0\n0::/\n")
        self.assertEqual(guard.cgroup_route(path), "cgroup")
        problems = run_check(alloc=1, visible_env=1, smi=guard.parse_smi_list(SMI_2.splitlines()[0] + "\n"),
                             cgroup_path=path, job_id="5")
        self.assertEqual(problems, [])

    def test_cgroup_path_pure_v2_unchanged(self) -> None:
        self.assertEqual(guard.parse_cgroup_path("0::/system.slice/slurmstepd.scope/job_9/step_0\n"),
                         "/system.slice/slurmstepd.scope/job_9/step_0")
        self.assertEqual(guard.parse_cgroup_path("0::/\n"), "/")
        self.assertEqual(guard.parse_cgroup_path(""), "")

    def test_devices_list_open(self) -> None:
        self.assertTrue(guard.devices_list_open("a *:* rwm\n"))
        self.assertFalse(guard.devices_list_open("c 195:0 rwm\nc 195:255 rwm\n"))

    def test_pid_in_job_does_not_match_job_id_prefix(self) -> None:
        self.assertTrue(guard.pid_in_job("0::/s/job_77/step_0", "77"))
        self.assertFalse(guard.pid_in_job("0::/s/job_770/step_0", "77"))
        self.assertFalse(guard.pid_in_job("0::/user.slice/x", "77"))


class RealNodeTests(unittest.TestCase):
    """Output captured on a real node: physical index 2, one device visible as GPU 0."""

    ENV = {"SLURM_JOB_GPUS": "2", "SLURM_GPUS_ON_NODE": "1", "CUDA_VISIBLE_DEVICES": "0"}
    SMI = "GPU 0: NVIDIA H100 80GB HBM3 (UUID: GPU-f412d81d-0000-1111-2222-333344445555)\n"

    def test_renumbered_indices_pass_by_count(self):
        alloc, src = guard.parse_alloc(self.ENV)
        self.assertEqual((alloc, src), (1, "SLURM_GPUS_ON_NODE"))
        self.assertEqual(guard.parse_visible(self.ENV), 1)
        smi = guard.parse_smi_list(self.SMI)
        self.assertEqual(run_check(alloc=alloc, alloc_src=src, visible_env=1, smi=smi), [])

    def test_job_gpus_fallback_counts_not_indices(self):
        self.assertEqual(guard.parse_alloc({"SLURM_JOB_GPUS": "2"})[0], 1)


class ConfinementTests(unittest.TestCase):
    LEAF_OPEN = "a *:* rwm\n"

    def test_leaf_open_but_one_of_one_visible_passes(self):
        self.assertEqual(run_check(alloc=1, visible_env=1, smi=["GPU-1eba0f94"], devices_list=[self.LEAF_OPEN, None]), [])
        self.assertEqual(guard.confinement([self.LEAF_OPEN], ["GPU-1eba0f94"], 1), "restricted")

    def test_four_visible_one_allocated_fails(self):
        smi = ["GPU-a", "GPU-b", "GPU-c", "GPU-d"]
        problems = run_check(alloc=1, visible_env=1, smi=smi, devices_list=[self.LEAF_OPEN])
        self.assertTrue(any("shows 4 GPU(s)" in p for p in problems))
        self.assertTrue(any("not enforced" in p for p in problems))

    def test_restricted_ancestor_and_unreadable(self):
        self.assertEqual(guard.confinement([self.LEAF_OPEN, "c 195:0 rwm\n"], ["a"] * 4, 1), "restricted")
        self.assertEqual(guard.confinement([None], ["a"] * 4, 1), "unknown")
        self.assertEqual(guard.confinement([], ["a"] * 4, 1), "unknown")


class Pep723Tests(unittest.TestCase):
    def test_every_script_has_a_pep723_header_with_requires_python(self):
        import re
        scripts = sorted(SCRIPTS.glob("orcd_*.py"))
        self.assertGreaterEqual(len(scripts), 8)
        for path in scripts:
            m = re.search(r"^# /// script\n((?:#.*\n)+?)# ///$", path.read_text(), re.M)
            self.assertIsNotNone(m, path.name)
            self.assertIn('requires-python = ">=3.10"', m.group(1), path.name)


class ClusterModeTests(unittest.TestCase):
    def test_on_cluster_rule_and_override(self):
        import os
        from unittest import mock
        import orcd_common as oc
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ORCD_MODE", None)
            with mock.patch("shutil.which", side_effect=lambda c: "/usr/bin/" + c):
                self.assertTrue(oc.on_cluster())
            with mock.patch("shutil.which", side_effect=lambda c: None if c == "squeue" else "/x"):
                self.assertFalse(oc.on_cluster())
            with mock.patch("shutil.which", return_value=None):
                self.assertFalse(oc.on_cluster())
                os.environ["ORCD_MODE"] = "local"
                self.assertTrue(oc.on_cluster())
            with mock.patch("shutil.which", return_value="/x"):
                os.environ["ORCD_MODE"] = "remote"
                self.assertFalse(oc.on_cluster())

    def test_run_remote_runs_locally_on_cluster(self):
        import os
        from unittest import mock
        import orcd_common as oc
        with mock.patch.dict(os.environ, {"ORCD_MODE": "local"}):
            self.assertEqual(oc.run_remote("echo hi; echo $((1+1))").split(), ["hi", "2"])
            with self.assertRaises(oc.OrcdError):
                oc.run_remote("exit 3")
            self.assertEqual(oc.run_remote("exit 3", check=False), "")
            self.assertTrue(oc.master_is_live())

    def test_require_uv_stops_without_uv(self):
        import os
        from unittest import mock
        import orcd_common as oc
        with mock.patch.dict(os.environ, {"ORCD_MODE": "local"}), \
                mock.patch.object(oc, "cluster_uv", return_value=""):
            with self.assertRaises(SystemExit):
                oc.require_uv()
        with mock.patch.dict(os.environ, {"ORCD_MODE": "remote"}):
            oc.require_uv()


class GuardCheckTests(unittest.TestCase):
    def test_clean_allocation_passes(self) -> None:
        self.assertEqual(run_check(), [])

    def test_sees_more_gpus_than_allocated(self) -> None:
        smi = guard.parse_smi_list(SMI_2 + "GPU 2: NVIDIA H100 (UUID: GPU-cccc-1)\nGPU 3: NVIDIA H100 (UUID: GPU-dddd-1)\n")
        problems = run_check(smi=smi)
        self.assertEqual(len(problems), 1)
        self.assertIn("shows 4 GPU(s) but SLURM_GPUS_ON_NODE allocates 2", problems[0])

    def test_visible_env_disagrees(self) -> None:
        self.assertIn("CUDA_VISIBLE_DEVICES names 1", run_check(visible_env=1)[0])

    def test_foreign_process_on_gpu(self) -> None:
        apps = guard.parse_compute_apps("4242, GPU-aaaa1111-2222-3333-4444-555566667777, python\n")
        problems = run_check(apps=apps, foreign_pids={4242})
        self.assertIn("pid 4242", problems[0])
        self.assertEqual(run_check(apps=apps, foreign_pids=set()), [])
        other = guard.parse_compute_apps("4242, GPU-zzzz-not-visible, python\n")
        self.assertEqual(run_check(apps=other, foreign_pids={4242}), [])

    def test_open_devices_list_and_wrong_cgroup(self) -> None:
        self.assertEqual(run_check(devices_list=["a *:* rwm\n"]), [])
        self.assertIn("job_77", run_check(cgroup_path="/user.slice/session-1.scope")[0])

    def test_no_slurm_or_no_allocation(self) -> None:
        problems = run_check(job_id="", alloc=None, alloc_src="", visible_env=None, cgroup_path="")
        self.assertEqual(len(problems), 2)

    def test_nvidia_smi_missing_with_gpus_allocated(self) -> None:
        self.assertIn("unavailable", run_check(smi=None)[0])


class CgroupNamespaceTests(unittest.TestCase):
    """``/proc/self/cgroup`` reads ``0::/`` inside a cgroup namespace, hiding job_<id>."""

    def test_hidden_path_detection(self) -> None:
        self.assertTrue(guard.cgroup_hidden(guard.parse_cgroup_path("0::/\n")))
        self.assertFalse(guard.cgroup_hidden("/system.slice/slurmstepd.scope/job_77/step_batch"))
        self.assertFalse(guard.cgroup_hidden("/user.slice/session-1.scope"))
        self.assertFalse(guard.cgroup_hidden(""))

    def test_matching_counts_pass(self) -> None:
        self.assertEqual(run_check(cgroup_path="/"), [])

    def test_more_gpus_visible_than_allocated_fails(self) -> None:
        problems = run_check(cgroup_path="/", alloc=1, visible_env=1)
        self.assertTrue(any("namespace" in p for p in problems), problems)
        self.assertTrue(any("shows 2 GPU(s)" in p for p in problems), problems)

    def test_foreign_process_fails(self) -> None:
        apps = guard.parse_compute_apps("4242, GPU-aaaa1111-2222-3333-4444-555566667777, python\n")
        problems = run_check(cgroup_path="/", apps=apps, foreign_pids={4242})
        self.assertEqual(len(problems), 1)
        self.assertIn("pid 4242", problems[0])

    def test_missing_cuda_visible_devices_fails(self) -> None:
        problems = run_check(cgroup_path="/", visible_env=None)
        self.assertEqual(len(problems), 1)
        self.assertIn("namespace", problems[0])

    def test_nvidia_smi_missing_fails(self) -> None:
        self.assertTrue(any("namespace" in p for p in run_check(cgroup_path="/", smi=None)))

    def test_route_names_path_taken(self) -> None:
        self.assertEqual(guard.cgroup_route("/"), "namespace-fallback")
        self.assertEqual(guard.cgroup_route("/s/job_77/step_batch"), "cgroup")


MIG_L = ("GPU 0: NVIDIA B300 SXM6 AC (UUID: GPU-13b567e0-a991-3548-1d3a-9c8678c05860)\n"
         "  MIG 3g.135gb    Device  0: (UUID: MIG-9764850a-440d-5884-a386-1fa79406887e)\n")
MIG_T_EMPTY = """| MIG devices:                                                                            |
| GPU  GI  CI  MIG |              Shared Memory-Usage |        Vol|        Shared         |
|  0    2   0   0  |              32MiB / 136704MiB   | 70      0 |  6   0    3    0    3 |
| Processes:                                                                              |
|  GPU   GI   CI              PID   Type   Process name                        GPU Memory |
|  No running processes found                                                             |
"""
MIG_T_BUSY = MIG_T_EMPTY.replace("|  No running processes found",
                                 "|    0    2    0          1031330      C   python          1000MiB |")


class MigTests(unittest.TestCase):
    def kw(self, **over):
        smi = guard.parse_smi_list(MIG_L)
        base = dict(alloc=1, alloc_src="SLURM_GPUS_ON_NODE", visible_env=1, smi=smi,
                    apps=guard.parse_compute_apps("1031330, GPU-13b567e0-a991-3548-1d3a-9c8678c05860, python\n"),
                    foreign_pids={1031330}, cgroup_path="/x/job_5/step_batch", job_id="5", devices_list=[],
                    cvd_text=smi[0], mig_table=guard.parse_smi_table(MIG_T_EMPTY))
        base.update(over)
        return guard.check(**base)

    def test_mig_instances_replace_parent(self) -> None:
        self.assertEqual(guard.parse_smi_list(MIG_L), ["MIG-9764850a-440d-5884-a386-1fa79406887e"])
        l3 = MIG_L + "  MIG 3g.135gb    Device  1: (UUID: MIG-bbbb)\nGPU 1: NVIDIA B300 (UUID: GPU-cccc)\n"
        self.assertEqual(guard.parse_smi_list(l3), ["MIG-9764850a-440d-5884-a386-1fa79406887e", "MIG-bbbb", "GPU-cccc"])

    def test_other_tenant_instance_passes(self) -> None:
        self.assertEqual(self.kw(), [])

    def test_foreign_pid_on_our_instance_fails(self) -> None:
        problems = self.kw(mig_table=guard.parse_smi_table(MIG_T_BUSY))
        self.assertEqual(len(problems), 1)
        self.assertIn("GI 2", problems[0])

    def test_cvd_names_unseen_instance_or_no_table(self) -> None:
        self.assertTrue(any("CUDA_VISIBLE_DEVICES" in p for p in self.kw(cvd_text="MIG-0000")))
        self.assertTrue(any("no MIG devices table" in p for p in self.kw(mig_table=(set(), []))))


NODE_OK = ("NodeName=n1 Arch=x86_64 CPUAlloc=4 Gres=gpu:h100:4(S:0-1) GresUsed=gpu:h100:1(IDX:0) "
           "State=MIXED CfgTRES=cpu=64,mem=500G,gres/gpu=4,gres/gpu:h100=4 AllocTRES=cpu=4 Reason=(null)")


class NodeHealthTests(unittest.TestCase):
    def health(self, line: str) -> str:
        return submit.node_unhealthy(submit.parse_node_line(line))

    def test_healthy(self) -> None:
        self.assertEqual(self.health(NODE_OK), "")

    def test_bad_states(self) -> None:
        for st in ("DOWN*", "IDLE+DRAIN", "DRAINING", "DRAINED", "MIXED+FAIL", "IDLE+NOT_RESPONDING",
                   "DOWN+INVALID_REG", "MAINT"):
            self.assertIn("state", self.health(NODE_OK.replace("State=MIXED", f"State={st}")), st)

    def test_reason_attached_to_state(self) -> None:
        line = NODE_OK.replace("State=MIXED", "State=DRAINED").replace(
            "Reason=(null)", "Reason=gpu fell off bus [root@2026-11-01T10:00:00]")
        self.assertIn("gpu fell off bus", self.health(line))

    def test_gres_count_mismatch(self) -> None:
        line = NODE_OK.replace("Gres=gpu:h100:4", "Gres=gpu:h100:3")
        self.assertIn("GRES mismatch", self.health(line))

    def test_gres_used_exceeds_configured(self) -> None:
        line = NODE_OK.replace("GresUsed=gpu:h100:1", "GresUsed=gpu:h100:5")
        self.assertIn("exceeds", self.health(line))

    def test_gpu_reason_on_usable_node(self) -> None:
        line = NODE_OK.replace("Reason=(null)", "Reason=XID 79 reported [root@2026-11-01T10:00:00]")
        self.assertIn("reason", self.health(line))

    def test_cpu_node_without_gres_is_healthy(self) -> None:
        line = "NodeName=c1 Gres=(null) State=IDLE CfgTRES=cpu=64,mem=500G AllocTRES= Reason=(null)"
        self.assertEqual(self.health(line), "")

    def test_skipped_nodes_lists_reasons_per_partition(self) -> None:
        bad = submit.parse_node_line(NODE_OK.replace("NodeName=n1", "NodeName=n2").replace("State=MIXED", "State=DOWN*"))
        bad["unhealthy"] = submit.node_unhealthy(bad)
        good = submit.parse_node_line(NODE_OK)
        good["unhealthy"] = ""
        live = {"members": {"p": ["n1", "n2"]}, "nodes": {"n1": good, "n2": bad}}
        out = submit.skipped_nodes(live, ["p"])
        self.assertEqual([(r["node"], r["partition"]) for r in out], [("n2", "p")])
        self.assertIn("DOWN", out[0]["reason"])


if __name__ == "__main__":
    unittest.main()

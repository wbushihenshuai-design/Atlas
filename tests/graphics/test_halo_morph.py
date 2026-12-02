"""Optional EGL checks of the shipped vertex shaders, using transform feedback."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

np = pytest.importorskip("numpy")
moderngl = pytest.importorskip("moderngl")
ROOT = Path(__file__).resolve().parents[2]


class Probe:
    def __init__(self, ctx, layer):
        self.ctx, self.layer = ctx, layer
        vertex = layer["vertex"].replace("attribute ", "in ").replace("varying ", "out ")
        end = vertex.rfind("}")
        vertex = vertex[:end] + "qaPosition = finalPos;\n" + vertex[end:]
        self.program = ctx.program(
            vertex_shader="#version 330\nuniform mat4 modelViewMatrix, projectionMatrix;\n"
            "in vec3 position;\nout vec3 qaPosition;\n" + vertex,
            varyings=["qaPosition", "vC"],
        )
        for name in ["modelViewMatrix", "projectionMatrix"]:
            if name in self.program:
                self.program[name].write(np.eye(4, dtype="f4").tobytes())

    def sample(self, angles, widths=0.5, **uniforms):
        angles = np.asarray(angles, dtype="f4")
        n = len(angles)
        outer = self.layer["order"] == 911
        if outer:
            positions = np.column_stack((np.cos(angles) * 0.9112, np.sin(angles) * 0.9112, np.zeros(n)))
            meta = np.column_stack((angles, np.full(n, 0.03), np.full(n, 0.5), np.full(n, 0.5)))
        else:
            positions = np.zeros((n, 3))
            meta = np.column_stack((angles, np.broadcast_to(widths, n), np.zeros(n), np.full(n, 0.5)))
        values = {**self.layer["uniforms"], "uFade": 1, "uTime": 12, **uniforms}
        for name, value in values.items():
            if name in self.program:
                self.program[name].value = tuple(value) if isinstance(value, list) else value
        buffers, inputs = [], []
        for name, data in [("position", positions), ("aM" if outer else "aG", meta)]:
            if name in self.program:
                buf = self.ctx.buffer(np.asarray(data, dtype="f4").tobytes())
                buffers.append(buf)
                inputs.append((buf, f"{data.shape[1]}f", name))
        vao = self.ctx.vertex_array(self.program, inputs)
        output = self.ctx.buffer(reserve=n * 6 * 4)
        vao.transform(output, mode=moderngl.POINTS, vertices=n)
        result = np.frombuffer(output.read(), dtype="f4").reshape(-1, 6).copy()
        vao.release()
        output.release()
        for buf in buffers:
            buf.release()
        return result


@pytest.fixture(scope="module")
def probes():
    if not shutil.which("node") or not (ROOT / "web/node_modules/jsdom").exists():
        pytest.skip("Run npm ci in web/ before the optional graphics checks")
    args = ["node", str(Path(__file__).with_name("export_halo.mjs"))]
    if os.environ.get("ATLAS_HALO_SOURCE"):
        args.append(os.environ["ATLAS_HALO_SOURCE"])
    layers = json.loads(subprocess.check_output(args, cwd=ROOT, text=True))
    try:
        ctx = moderngl.create_standalone_context(backend="egl")
    except Exception as exc:
        pytest.skip(f"EGL unavailable: {exc}")
    framebuffer = ctx.simple_framebuffer((4, 4))
    framebuffer.use()
    result = {layer["order"]: Probe(ctx, layer) for layer in layers}
    yield result
    for probe in result.values():
        probe.program.release()
    framebuffer.release()
    ctx.release()


def test_ribbon_does_not_collapse_anywhere_while_returning_to_circle(probes):
    """A closed seam alone is insufficient: the 3D cross-section must remain wide."""
    angles = np.linspace(0, 2 * np.pi, 720, endpoint=False)
    paired = np.repeat(angles, 2)
    widths = np.tile([0.05, 0.95], len(angles))
    minimum = float("inf")
    for phase in [0, 14, 137, 1000]:
        for morph in np.linspace(0, 1, 101):
            positions = probes[912].sample(paired, widths, uPhase=phase, uListen=morph).reshape(-1, 2, 6)
            width = np.linalg.norm(positions[:, 0, :3] - positions[:, 1, :3], axis=1)
            minimum = min(minimum, float(width.min()))
    assert minimum > 0.08, f"Ribbon collapsed to width {minimum}"


def test_3d_twisted_infinity_crosses_over_under_with_open_lobe(probes):
    """The listening morph is a TRUE 3D twisted ribbon ("拧麻花"), not a flat peanut:
    the two center strands cross over/under in Z, the lobes stay open & symmetric,
    and every morph step 0->1->0 stays finite, continuous and uncollapsed."""
    def midline(sample_angles, morph):
        edges = probes[912].sample(
            np.repeat(sample_angles, 2), np.tile([0.0, 1.0], len(sample_angles)),
            uPhase=14, uListen=morph,
        ).reshape(-1, 2, 6)
        return edges.mean(axis=1)

    # 1. Center crossings at theta=pi/2 (front) and 3pi/2 (back): x~0, y~0, clear Z separation.
    front, back = midline(np.array([np.pi / 2, 3 * np.pi / 2]), 1.0)
    assert abs(front[0]) < 0.08 and abs(back[0]) < 0.08, (front, back)
    assert abs(front[1]) < 0.08 and abs(back[1]) < 0.08, (front, back)
    assert front[2] - back[2] > 0.45, f"no 3D over/under separation: {front[2]} vs {back[2]}"

    # 2. Open, balanced teardrop lobes on both sides.
    right = midline(np.linspace(-np.pi / 2 + 0.02, np.pi / 2 - 0.02, 240), 1.0)
    left = midline(np.linspace(np.pi / 2 + 0.02, 3 * np.pi / 2 - 0.02, 240), 1.0)
    assert right[:, 0].max() > 1.1 and left[:, 0].min() < -1.1
    assert np.abs(right[:, 1]).max() > 0.65 and np.abs(left[:, 1]).max() > 0.65

    # 3. All 101 morph steps from 0 to 1 and back: finite, continuous, never collapsed.
    angles = np.linspace(0, 2 * np.pi, 360, endpoint=False)
    paired = np.repeat(angles, 2)
    widths = np.tile([0.05, 0.95], len(angles))
    steps = np.concatenate([np.linspace(0, 1, 101), np.linspace(1, 0, 101)[1:]])
    prev = None
    for morph in steps:
        pos = probes[912].sample(paired, widths, uPhase=14, uListen=morph).reshape(-1, 2, 6)
        assert np.isfinite(pos).all(), f"non-finite vertex at morph {morph}"
        width = np.linalg.norm(pos[:, 0, :3] - pos[:, 1, :3], axis=1)
        assert width.min() > 0.08, f"3D cross-section collapsed at morph {morph}"
        center = pos.mean(axis=1)
        if prev is not None:
            jump = np.linalg.norm(center - prev, axis=1).max()
            assert jump < 0.05, f"discontinuous morph jump {jump} at {morph}"
        prev = center


def test_seams_stay_closed_with_residual_speaking_and_phase_wrap(probes):
    angles = [0.00001, 2 * np.pi - 0.00001, np.pi - 0.00001, np.pi + 0.00001,
              np.pi / 2 - 0.00001, np.pi / 2 + 0.00001,
              3 * np.pi / 2 - 0.00001, 3 * np.pi / 2 + 0.00001]
    for probe in probes.values():
        for flow in [0, 1.8, 2 * np.pi - 0.00001]:
            for morph in [0, 0.15, 0.5, 0.85, 1]:
                for speak in [0, 0.04, 0.5, 1]:
                    result = probe.sample(angles, uPhase=14, uFlowPhase=flow, uListen=morph, uSpeak=speak)
                    paired = result.reshape(-1, 2, 6)
                    assert np.isfinite(result).all()
                    assert np.linalg.norm(paired[:, 0, :3] - paired[:, 1, :3], axis=1).max() < 0.002
                    assert np.linalg.norm(paired[:, 0, 3:] - paired[:, 1, 3:], axis=1).max() < 0.002

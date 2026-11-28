"""The daemon wires both cflow v2 mesh hooks (claunch-gbja0, claunch-az237.16).

Two bridges between the engine and the mesh run one way each, and both fail
silently when they are missing: a delivery that should end a ``wait.wake`` wait
types nothing that ends it, and a wait entered after its answer arrived reads
no record and wakes on nothing. Nothing else starts ``_serve``, so without
this test deleting either line leaves the whole suite green while the feature
is dead.
"""

from __future__ import annotations

from claude_launcher.cflow2 import runtime
from claude_launcher.daemon import __main__ as daemon_main


class _Mesh:
    def __init__(self):
        self.delivered_hooks = []

    def wake_history(self, session, since):
        return []


class _Clock:
    def mesh_delivered(self, session, messages):
        pass


def test_the_daemon_wires_the_delivery_hook_and_the_record_lookup(monkeypatch):
    monkeypatch.setattr(runtime, "WAKE_HISTORY_FN", None)
    mesh, clock = _Mesh(), _Clock()

    daemon_main._wire_cflow2_hooks(mesh, clock)

    assert mesh.delivered_hooks == [clock.mesh_delivered]
    assert runtime.WAKE_HISTORY_FN == mesh.wake_history

"""RTA-X0295: an Orca upload answer from the Hub names live_hash / system_hash, and PC Sync records it."""
from sw_sync import sync_io

from test_orca_sync import OrcaClient, _run, _state, env  # noqa: F401  (env is a fixture)


class HubShapedClient(OrcaClient):
    """Answers each upload as the Hub's routes do: the route's own key, never an orca_ prefix."""

    def upload(self, kind, data, user_id=None, partial=None):
        res = super().upload(kind, data, user_id, partial)
        plain = "live_hash" if kind.endswith("live") else "system_hash"
        return {plain: res[f"{kind}_hash"]}


def test_orca_upload_records_the_hubs_hash(env):  # noqa: F811
    folders, orca, dirs = env
    st = _state(folders, orca)
    st.update(orca_live_hash=None, orca_system_hash=None)
    c = HubShapedClient(st)
    assert _run(c, folders, orca, dirs) == "uploaded"
    uploaded = sync_io.load_state(dirs)["uploaded"]
    assert uploaded["orca_live"]["server"] == c.st["orca_live_hash"]
    assert uploaded["orca_system"]["server"] == c.st["orca_system_hash"]

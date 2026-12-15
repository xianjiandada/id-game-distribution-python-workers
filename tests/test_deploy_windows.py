"""使用临时目录和服务替身，禁止操作本机生产服务。"""
import sqlite3
from unittest.mock import Mock, call

import pytest

from scripts import deploy_windows as deploy


@pytest.mark.parametrize("scenario", ["success", "busy", "pending", "late", "unhealthy"])
def test_deploy_and_rollback(tmp_path, monkeypatch, scenario):
    live, stage, backup = [tmp_path / p for p in ("live", "stage", "backup")]
    backup.mkdir()
    for root in (live, stage):
        (root / "app").mkdir(parents=True)
        (root / "app/main.py").write_text(root.name)
        (root / "requirements.txt").write_text(root.name)
    (live / "production.env").write_text("existing")
    (live / "data").mkdir()
    db = sqlite3.connect(live / "data/worker.db")
    db.executescript("CREATE TABLE worker_job(finishedAt TEXT); CREATE TABLE worker_callback(jobID TEXT);")
    if scenario == "busy":
        db.execute("INSERT INTO worker_job VALUES(NULL)")
    if scenario == "pending":
        db.execute("INSERT INTO worker_callback VALUES('pending')")
    db.commit()

    def simulate(action):
        if scenario == "late" and action == "Stop":
            db.execute("INSERT INTO worker_callback VALUES('late')")
            db.commit()

    service = Mock(side_effect=simulate)
    monkeypatch.setattr(deploy, "LIVE", live)
    monkeypatch.setattr(deploy, "service", service)
    monkeypatch.setattr(deploy, "health", Mock(side_effect=[RuntimeError("health"), None]
                        if scenario == "unhealthy" else None))
    if scenario == "success":
        deploy.switch(stage, backup)
        assert service.call_args_list == [call("Stop"), call("Start")]
        assert (backup / "app/main.py").read_text() == "live"
    else:
        with pytest.raises(RuntimeError):
            deploy.switch(stage, backup)
        if scenario in ("busy", "pending"):
            service.assert_not_called()
        else:
            assert service.call_args == call("Start")
    db.close()
    expected = "stage" if scenario == "success" else "live"
    assert (live / "app/main.py").read_text() == expected
    assert (live / "requirements.txt").read_text() == expected
    assert (live / "production.env").read_text() == "existing"

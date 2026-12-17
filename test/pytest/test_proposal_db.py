"""The proposal database of PROXIMA1, on a Redis server of its own."""

import datetime
import shutil
import socket
import subprocess
import time

import pytest

redis = pytest.importorskip("redis")

from mxcubecore.HardwareObjects.SOLEIL.SOLEILSession import SOLEILSession
from mxcubecore.scripts.proposal_db import ProposalDatabase


@pytest.fixture
def db(tmp_path):
    if not shutil.which("redis-server"):
        pytest.skip("no redis-server")
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    server = subprocess.Popen(
        ["redis-server", "--port", str(port), "--bind", "127.0.0.1", "--save", "", "--dir", str(tmp_path)],
        stdout=subprocess.DEVNULL)
    db = ProposalDatabase(host="127.0.0.1", port=port)
    for _ in range(50):
        try:
            db.redis_client.ping()
            break
        except redis.ConnectionError:
            time.sleep(0.1)
    yield db
    server.terminate()
    server.wait()


def at(**ago):
    """Date and time some time ago, as staff type them."""
    when = datetime.datetime.now() - datetime.timedelta(**ago)
    return when.strftime("%d/%m/%Y"), when.strftime("%H:%M")


def test_lists_the_latest_first_with_their_status(db):
    db.enable_proposal("20100001", *at(hours=25))
    db.enable_proposal("20100002", *at(hours=-2))
    db.enable_proposal("20100003", *at(hours=23))
    db.enable_proposal("20100001", *at(days=400))
    assert [(p["proposal_number"], p["status"]) for p in db.list_proposals()] == [
        ("20100002", "upcoming"),
        ("20100003", "active"),
        ("20100001", "expired"),
        ("20100001", "expired"),
    ]
    date, at_time = at(hours=23)
    assert (db.list_proposals()[1]["date"], db.list_proposals()[1]["time"]) == (date, at_time)


def test_enabled_for_24_hours(db):
    db.enable_proposal("20100001", *at(hours=25))
    db.enable_proposal("20100002", *at(hours=-2))
    db.enable_proposal("20100003", *at(hours=23))
    enabled = [n for n in range(20100001, 20100005) if db.is_proposal_enabled(str(n))]
    assert enabled == [20100003]


@pytest.mark.parametrize(
    "values, named",
    [
        (("2010002", "19/03/2025", "09:00"), "number"),
        (("20100025\n", "19/03/2025", "09:00"), "number"),
        (("20100025", "31/02/2025", "09:00"), "Date"),
        (("20100025", "2025-03-19", "09:00"), "Date"),
        (("20100025", "19/03/2025", "24:00"), "Time"),
    ],
)
def test_refuses_bad_values(db, values, named):
    with pytest.raises(ValueError, match=named):
        db.enable_proposal(*values)
    assert db.list_proposals() == []


def test_login_follows_the_database(db):
    class Ldap:
        def login(self, *_):
            return True, ""

    session = SOLEILSession("session")
    session.ldap_ho, session.proposal_db = Ldap(), db
    db.enable_proposal("20100001", *at(hours=25))
    db.enable_proposal("20100003", *at(minutes=1))
    assert session.px1_authorisation("20100001", "x") == (False, True)
    assert session.px1_authorisation("20100003", "x") == (True, True)
    assert session.px1_authorisation("staff", "x", check_proposal=False) == (True, True)

"""One-table JSONB roster migration, validation and reviewed import audit regressions."""

import asyncio
import json
from datetime import datetime, timezone
from uuid import uuid4

import psycopg
import pytest
from test_v23_schema_pg import alembic
from test_v23_schema_pg import dsn as dsn

from workshop_api.db import V23Database
from workshop_api.roster_sync import RosterSnapshot, import_roster_file, load_roster_file


def test_current_array_migration_preserves_team_id_members_and_known_timestamps(dsn):
    alembic(dsn,"upgrade","0012_workbench_user_roles")
    wid=uuid4()
    legacy=datetime(2026,12,20,tzinfo=timezone.utc)
    with psycopg.connect(dsn) as conn:
        conn.execute(
            """INSERT INTO workbench.team_workspaces(id,official_team_id,team_name,
            member_nt,roster_revision,read_only,is_active,roster_updated_at)
            VALUES(%s,'legacy-team','Retained team',ARRAY['member-b','member-a'],4,true,true,%s)""",
            (wid,legacy),
        )
    alembic(dsn,"upgrade","head")
    with psycopg.connect(dsn) as conn:
        row=conn.execute(
            """SELECT id,official_team_id,team_name,members,read_only,
            create_time,update_time,update_nt FROM workbench.team_workspaces WHERE id=%s""",
            (wid,),
        ).fetchone()
        assert row==(wid,"legacy-team","Retained team",[
            {"nt":"member-a","username":None},{"nt":"member-b","username":None},
        ],True,None,legacy,None)
        columns={r[0] for r in conn.execute(
            """SELECT column_name FROM information_schema.columns
            WHERE table_schema='workbench' AND table_name='team_workspaces'"""
        ).fetchall()}
        assert columns=={"id","official_team_id","team_name","members","read_only","create_time","update_time","update_nt"}
        with pytest.raises(psycopg.errors.CheckViolation),conn.transaction():
            conn.execute("INSERT INTO workbench.team_workspaces(official_team_id,team_name) VALUES('missing-actor','New team')")
        for invalid in (
            {},
            ["member"],
            [{"nt":"member","username":None},{"nt":"member","username":"Name"}],
            [{"nt":" member","username":None}],
            [{"nt":"","username":None}],
            [{"nt":"member","username":4}],
            [{"nt":"member"}],
            [{"nt":"member","username":None,"extra":"unapproved"}],
            [{"username":"Name"}],
            [{"nt":4,"username":"Name"}],
        ):
            with pytest.raises(psycopg.errors.CheckViolation),conn.transaction():
                conn.execute("UPDATE workbench.team_workspaces SET members=%s::jsonb WHERE id=%s",
                             (json.dumps(invalid),wid))
        with pytest.raises(psycopg.errors.CheckViolation),conn.transaction():
            conn.execute("UPDATE workbench.team_workspaces SET members=%s::jsonb WHERE id=%s",
                         (json.dumps([{"nt":"n"+str(i),"username":None} for i in range(1001)]),wid))
        assert conn.execute("SELECT members FROM workbench.team_workspaces WHERE id=%s",(wid,)).fetchone()[0]==row[3]


def test_structured_roster_input_shape_and_legacy_compatibility(tmp_path):
    path=tmp_path/"roster.json"
    base={"teamId":"Team-A","teamName":"Demo"}
    path.write_text(json.dumps([{**base,"members":[{"nt":"member","username":"Tester"}]}]),encoding="utf-8")
    snapshot=load_roster_file(path)[0]
    assert snapshot.members==(("member","Tester"),)
    assert snapshot.expected_update_time is None
    path.write_text(json.dumps([{**base,"members":[{"nt":"中文員工","username":"王小明"}]}],ensure_ascii=False),encoding="utf-8")
    assert load_roster_file(path)[0].members==(("中文員工","王小明"),)
    path.write_text(json.dumps([{**base,"memberNt":["member"],"isActive":True,"revision":1}]),encoding="utf-8")
    legacy=load_roster_file(path)[0]
    assert legacy.members==(("member",None),)
    for invalid in (
        {**base,"members":[{"nt":"member","username":"Tester"}],"memberNt":["member"]},
        {**base,"members":[{"nt":"member","username":"Tester"},{"nt":"member","username":"Name"}]},
        {**base,"members":[{"nt":"member","username":None}]},
        {**base,"members":[{"nt":"member","username":12}]},
        {**base,"members":[{"nt":"member"}]},
        {**base,"members":[{"nt":"member","username":"Name","extra":"invalid"}]},
        {**base,"members":"member"},
        {**base,"memberNt":["member"],"isActive":False,"revision":1},
        {**base,"members":[{"nt":"member","username":"Tester"}],"expectedUpdateTime":"2026-12-20T00:00:00"},
    ):
        path.write_text(json.dumps([invalid]),encoding="utf-8")
        with pytest.raises(ValueError):
            load_roster_file(path)


def test_roster_metadata_enrichment_and_legacy_reimport_preserve_known_usernames(dsn):
    alembic(dsn,"upgrade","head")

    async def scenario():
        db=V23Database(dsn,allow_local_plaintext=True)
        legacy=RosterSnapshot("Team-A","Demo",(("member",None),))
        try:
            with pytest.raises(ValueError):
                await import_roster_file(db,(legacy,),apply=True)
            assert await import_roster_file(db,(legacy,),apply=True,operator_nt="import-a")=={
                "created":1,"updated":0,"replayed":0,
            }
            def state():
                with psycopg.connect(dsn) as conn:
                    return conn.execute("""SELECT id,members,create_time,update_time,update_nt,read_only
                        FROM workbench.team_workspaces WHERE official_team_id='Team-A'""").fetchone()
            original=state()
            assert original[1]==[{"nt":"member","username":None}]
            assert original[2] and original[3] and original[4]=="import-a"
            named=RosterSnapshot("Team-A","Demo",(("member","Tester"),),expected_update_time=original[3].astimezone(timezone.utc))
            assert await import_roster_file(db,(named,),operator_nt="import-b")=={
                "created":0,"updated":1,"replayed":0,
            }
            assert state()==original
            assert await import_roster_file(db,(named,),apply=True,operator_nt="import-b")=={
                "created":0,"updated":1,"replayed":0,
            }
            filled=state()
            assert filled[0]==original[0] and filled[1]==[{"nt":"member","username":"Tester"}]
            assert filled[2]==original[2] and filled[3]>original[3] and filled[4]=="import-b"
            # Known changed name without matching reviewed timestamp is rejected.
            conflict=RosterSnapshot("Team-A","Demo",(("member","Other"),))
            with pytest.raises(ValueError):
                await import_roster_file(db,(conflict,),apply=True,operator_nt="import-c")
            assert state()==filled
            assert await import_roster_file(db,(legacy,),apply=True,operator_nt="import-c")=={
                "created":0,"updated":0,"replayed":1,
            }
            assert state()==filled
            with psycopg.connect(dsn) as conn:
                conn.execute("UPDATE workbench.team_workspaces SET read_only=true,update_time=clock_timestamp(),update_nt='policy-fixture' WHERE id=%s",(original[0],))
            frozen=state()
            newer=RosterSnapshot("Team-A","Demo",(("member",None),("other",None),("中文員工","王小明")),expected_update_time=frozen[3].astimezone(timezone.utc))
            assert await import_roster_file(db,(newer,),apply=True,operator_nt="import-c")=={
                "created":0,"updated":1,"replayed":0,
            }
            advanced=state()
            assert advanced[0]==original[0] and advanced[1]==[
                {"nt":"member","username":"Tester"},{"nt":"other","username":None},{"nt":"中文員工","username":"王小明"},
            ]
            assert advanced[2]==original[2] and advanced[3]>filled[3]
            assert advanced[4]=="import-c" and advanced[5] is True
            stale=RosterSnapshot("Team-A","Demo",(("member",None),),expected_update_time=filled[3].astimezone(timezone.utc))
            with pytest.raises(ValueError,match="stale"):
                await import_roster_file(db,(stale,),apply=True,operator_nt="import-d")
            assert state()==advanced
        finally:
            await db.dispose()
    asyncio.run(scenario())


def test_migration_rejects_inactive_members_and_retains_empty_team_readonly(dsn):
    alembic(dsn,"upgrade","0012_workbench_user_roles")
    with psycopg.connect(dsn) as conn:
        wid=conn.execute("""INSERT INTO workbench.team_workspaces
            (official_team_id,team_name,member_nt,roster_revision,is_active)
            VALUES('inactive-team','Former team',ARRAY['former'],0,false) RETURNING id""").fetchone()[0]
    result=alembic(dsn,"upgrade","head",ok=False)
    assert result.returncode!=0
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT member_nt,is_active FROM workbench.team_workspaces WHERE id=%s",(wid,)).fetchone()==(["former"],False)
        conn.execute("UPDATE workbench.team_workspaces SET member_nt='{}'::text[] WHERE id=%s",(wid,))
        # An empty historical inactive team is still unsafe while work is unresolved.
        job=uuid4()
        conn.execute("""INSERT INTO workbench.generation_jobs(id,workspace_id,created_by,request_id,
            request_fingerprint,source_type,name,input_state,upload_owner,upload_fence,upload_lease_until)
            VALUES(%s,%s,'former',%s,%s,'image','SINGLE-Legacy','uploading',%s,1,
            clock_timestamp()+interval '10 minutes')""",(job,wid,uuid4(),"a"*64,uuid4()))
    blocked=alembic(dsn,"upgrade","head",ok=False)
    assert blocked.returncode!=0
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT input_state FROM workbench.generation_jobs WHERE id=%s",(job,)).fetchone()==("uploading",)
        conn.execute("""UPDATE workbench.generation_jobs SET input_state='upload_failed',
            upload_owner=NULL,upload_lease_until=NULL,upload_error_code='FIXTURE',
            upload_error_message='Reconciled fixture' WHERE id=%s""",(job,))
    alembic(dsn,"upgrade","head")
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT members,read_only,create_time,update_nt FROM workbench.team_workspaces WHERE id=%s",(wid,)).fetchone()==([],True,None,None)
        assert conn.execute("SELECT input_state FROM workbench.generation_jobs WHERE id=%s",(job,)).fetchone()==("upload_failed",)

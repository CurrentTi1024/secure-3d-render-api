"""Store existing Robot Library resource links in Common Config."""

import json
from uuid import NAMESPACE_URL, uuid5

from alembic import op
from sqlalchemy import text

revision = "0015_links_nt_lookup"
down_revision = "0014_workbench_schema_v24"
branch_labels = None
depends_on = None

# Existing resource directory, moved from the web bundle without changing links.
LINKS = (
    ("abb", "ABB", "https://www.abb.com/global/en/areas/robotics/products"),
    ("denso", "DENSO", "https://www.denso-wave.com/en/robot/"),
    ("fanuc", "FANUC", "https://www.fanuc.eu/eu-en/robot-finder"),
    ("kassow-robots", "Kassow Robots", "https://www.kassowrobots.com/products/7-axis-collaborative-robot-arm-kr-series"),
    ("kawasaki", "Kawasaki Robotics", "https://kawasakirobotics.com/tw/products/"),
    ("kuka", "KUKA", "https://www.kuka.com/en-de/products/robot-systems/industrial-robots"),
    ("mitsubishi-electric", "Mitsubishi Electric", "https://www.mitsubishielectric.com/fa/products/rbt/robot/"),
    ("onrobot", "OnRobot", "https://onrobot.com/en/products"),
    ("qb-robotics", "qbrobotics", "https://qbrobotics.com/"),
    ("robotiq", "Robotiq", "https://robotiq.com/products/adaptive-grippers"),
    ("staubli", "Stäubli", "https://www.staubli.com/global/en/robotics/products/industrial-robots/cleanroom.html"),
    ("techman", "Techman Robot", "https://www.tm-robot.com/zh-hant/product/tm-ai-cobot-s-series"),
    ("universal-robots", "Universal Robots", "https://www.universal-robots.com/products/"),
    ("wonik", "Wonik Robotics", "https://wonikrobotics.com/en/sub/product/hand.php"),
    ("yaskawa", "Yaskawa Motoman", "https://www.motoman.com/en-us/products/robots/industrial"),
)


def upgrade():
    db = op.get_bind()
    db.exec_driver_sql(
        "ALTER TABLE workbench.common_configs DROP CONSTRAINT common_configs_config_group_check"
    )
    db.exec_driver_sql("""
        ALTER TABLE workbench.common_configs ADD CONSTRAINT common_configs_config_group_check
        CHECK(config_group IN ('vendor','category','workbench_policy','maintenance','job_policy',
                               'robot_library_link'))
    """)
    db.exec_driver_sql("""
        ALTER TABLE workbench.common_configs ADD CONSTRAINT common_configs_resource_link_check
        CHECK(config_group<>'robot_library_link' OR (
            jsonb_typeof(config_value)='object'
            AND jsonb_typeof(config_value->'label')='string'
            AND length(btrim(config_value->>'label')) BETWEEN 1 AND 256
            AND (config_value->>'label')=btrim(config_value->>'label')
            AND jsonb_typeof(config_value->'url')='string'
            AND length(config_value->>'url') BETWEEN 1 AND 2048
            AND (config_value->>'url') ~ '^https?://'
        ) IS TRUE)
    """)
    db.exec_driver_sql("""
        COMMENT ON COLUMN workbench.common_configs.config_group IS
        'vendor / category / workbench_policy / maintenance / job_policy / robot_library_link；廠商連結為 DBA 維護的公開唯讀配置'
    """)
    db.exec_driver_sql("""
        COMMENT ON COLUMN workbench.common_configs.config_value IS
        'jsonb；依 group 定義；robot_library_link 為 {label:string,url:absolute HTTP(S) string}，值由 DBA 維護'
    """)
    for order, (key, label, url) in enumerate(LINKS):
        db.execute(
            text("""INSERT INTO workbench.common_configs
                (id,config_group,config_key,config_value,sort_order,is_active,updated_by)
                VALUES(:id,'robot_library_link',:key,CAST(:value AS jsonb),:sort,true,'migration:links')
                ON CONFLICT(config_group,config_key) DO NOTHING"""),
            {"id": uuid5(NAMESPACE_URL, "workbench-robot-library-link:" + key),
             "key": key, "value": json.dumps({"label": label, "url": url}, ensure_ascii=False),
             "sort": order},
        )


def downgrade():
    # Link rows may have been changed by DB operators. Do not erase them.
    raise RuntimeError("Forward-only migration; links may contain operator changes.")

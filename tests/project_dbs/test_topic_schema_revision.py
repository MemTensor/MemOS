"""Verify the domain retirement upgrade without losing existing Topic data."""

from memos.project_dbs.postgres import install_schema, render_ddl


def test_upgrade_preserves_topic_and_legacy_domain_metadata(pg_conn, scratch_schema):
    schema = scratch_schema("pm_topics_revision")
    ddl = render_ddl(8, "simple", schema)
    with pg_conn.cursor() as cursor:
        cursor.execute(ddl)
        cursor.execute(f"""
            INSERT INTO {schema}.spaces (id, project_id, space_name)
            VALUES ('space', 'project', 'project space');
            CREATE TABLE {schema}.domains (id text PRIMARY KEY, domain text NOT NULL);
            INSERT INTO {schema}.domains (id, domain) VALUES ('domain', 'Engineering');
            ALTER TABLE {schema}.topics
                ADD COLUMN domain_id text REFERENCES {schema}.domains(id);
            INSERT INTO {schema}.topics
                (id, space_id, domain_id, topic_name, topic_summary, topic_description,
                 extra, first_chat_time, last_chat_time)
            VALUES ('topic', 'space', 'domain', 'Topic', 'Summary', 'Description',
                    '{{"metadata_generation": 1}}', now(), now());
        """)
        assert install_schema(cursor, ddl, schema) == "upgraded"
        assert install_schema(cursor, ddl, schema) == "current"
        cursor.execute(
            f"""SELECT topic_name, topic_summary, extra, to_regclass(%s)
                FROM {schema}.topics WHERE id = 'topic'""",
            (f"{schema}.domains",),
        )
        assert cursor.fetchone() == (
            "Topic",
            "Summary",
            {"metadata_generation": 1, "legacy_domain_id": "domain"},
            None,
        )
        cursor.execute(f"SELECT domain FROM {schema}.legacy_domains_v2 WHERE id = 'domain'")
        assert cursor.fetchone() == ("Engineering",)

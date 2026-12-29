"""No trigger or function may reach, as its caller, into a schema or table the caller has no right to (F114).

The cases come from the catalogue of a fully migrated database, so a later migration is checked too. A body runs with
the rights of whoever fired or called it, unless it is SECURITY DEFINER; a foreign key's cascade fires the triggers of
the child table as the role that started the delete or the update.
"""
import re

import pytest

_EVENTS = {"INSERT": 4, "DELETE": 8, "UPDATE": 16}  # event name -> its bit in pg_trigger.tgtype
_USE = re.compile(  # one schema-qualified use in a function body: the verb before it, schema, name, "(" for a call
    r"(?:\b(UPDATE|INSERT\s+INTO|DELETE\s+FROM|FROM|JOIN)\s+(?:ONLY\s+)?)?\b([a-z_]\w*)\.([a-z_]\w*)\b(\s*\()?",
    re.IGNORECASE)
_PRIVILEGE = {"UPDATE": "UPDATE", "INSERT INTO": "INSERT", "DELETE FROM": "DELETE",
              "FROM": "SELECT", "JOIN": "SELECT"}  # the verb in a body -> the table privilege it needs


def _code(body):
    """The body without comments and string literals."""
    return re.sub(r"'(?:[^']|'')*'", "''", re.sub(r"--[^\n]*|/\*.*?\*/", " ", body, flags=re.S))


class _Catalogue:
    """What the reach check reads once from one database."""

    def __init__(self, conn):
        self.conn = conn  # the open connection, for the privilege questions
        self.asked = {}  # (query, arguments) -> answer
        rows = conn.execute
        self.schemas = {r[0] for r in rows(  # the product's own schemas
            "SELECT nspname FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname<>'information_schema'")}
        self.tables = {(r[0], r[1]): r[2] for r in rows(  # (schema, name) -> oid of a table or a view
            "SELECT n.nspname,c.relname,c.oid FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE c.relkind IN ('r','p','v','m','f') AND n.nspname !~ '^pg_' AND n.nspname<>'information_schema'")}
        self.functions = {}  # oid -> (schema, name, definer, owner, body)
        for oid, schema, name, definer, owner, body in rows(
                "SELECT p.oid,n.nspname,p.proname,p.prosecdef,pg_get_userbyid(p.proowner),p.prosrc FROM pg_proc p "
                "JOIN pg_namespace n ON n.oid=p.pronamespace JOIN pg_language l ON l.oid=p.prolang "
                "WHERE l.lanname IN ('plpgsql','sql') AND n.nspname !~ '^pg_' AND n.nspname<>'information_schema'"):
            self.functions[oid] = (schema, name, definer, owner, body)
        self.named = {}  # (schema, name) -> oids of every overload
        for oid, (schema, name, *_rest) in self.functions.items():
            self.named.setdefault((schema, name), []).append(oid)
        self.triggers = {}  # table oid -> [(trigger name, tgtype, function oid)]
        for table, name, kind, function in rows(
                "SELECT tgrelid,tgname,tgtype,tgfoid FROM pg_trigger WHERE NOT tgisinternal"):
            self.triggers.setdefault(table, []).append((name, kind, function))
        self.cascades = {}  # (table oid, event) -> [(child oid, event)] that a foreign key starts there
        for parent, child, delete, update in rows(
                "SELECT confrelid,conrelid,confdeltype,confupdtype FROM pg_constraint WHERE contype='f'"):
            if delete in "cnd":
                self.cascades.setdefault((parent, "DELETE"), []).append((child, "DELETE" if delete == "c" else "UPDATE"))
            if update in "cnd":
                self.cascades.setdefault((parent, "UPDATE"), []).append((child, "UPDATE"))
        self.roles = [r[0] for r in rows("SELECT rolname FROM pg_roles WHERE rolname LIKE 'sw\\_%' ORDER BY 1")]

    def may(self, question, *args):
        key = (question, args)
        if key not in self.asked:
            self.asked[key] = self.conn.execute(f"SELECT {question}", args).fetchone()[0]
        return self.asked[key]

    def writes(self, role, table, event):
        if event == "DELETE":
            return self.may("has_table_privilege(%s,%s::oid,'DELETE')", role, table)
        return self.may("has_any_column_privilege(%s,%s::oid,%s)", role, table, event)


def _reach(cat):
    """Every '<role>: <path> needs <right>' that the catalogue allows to happen and the role lacks."""
    wrong, seen = set(), set()

    def body(role, function, path):
        schema, name, definer, owner, source = cat.functions[function]
        role = owner if definer else role
        if ("f", role, function) in seen:
            return
        seen.add(("f", role, function))
        here = f"{path} > {schema}.{name}()"
        for verb, to_schema, to_name, call in _USE.findall(_code(source)):
            verb = " ".join(verb.upper().split())
            key = (to_schema.lower(), to_name.lower())
            if key[0] not in cat.schemas:
                continue  # a record or a row variable, e.g. NEW.id
            is_table = key in cat.tables and (not call or verb == "INSERT INTO")
            if not is_table and not (call and key in cat.named):
                continue
            if not cat.may("has_schema_privilege(%s,%s,'USAGE')", role, key[0]):
                wrong.add(f"{role}: {here} needs USAGE on schema {key[0]}")
                continue
            if is_table:
                right = _PRIVILEGE.get(verb)
                if right is None:
                    continue
                table = cat.tables[key]
                held = cat.writes(role, table, right) if right in _EVENTS else cat.may(
                    "has_any_column_privilege(%s,%s::oid,'SELECT')", role, table)
                if not held:
                    wrong.add(f"{role}: {here} needs {right} on {key[0]}.{key[1]}")
                elif right in _EVENTS:
                    touch(role, table, right, here)
            else:
                overloads = cat.named[key]
                runnable = [f for f in overloads if cat.may("has_function_privilege(%s,%s::oid,'EXECUTE')", role, f)]
                if not runnable:
                    wrong.add(f"{role}: {here} needs EXECUTE on {key[0]}.{key[1]}()")
                for callee in runnable:
                    body(role, callee, here)

    def touch(role, table, event, path):
        if ("t", role, table, event) in seen:
            return
        seen.add(("t", role, table, event))
        for name, kind, function in cat.triggers.get(table, ()):
            if kind & _EVENTS[event] and function in cat.functions:
                body(role, function, f"{path} > trigger {name}")
        for child, then in cat.cascades.get((table, event), ()):
            touch(role, child, then, f"{path} > cascade")

    for role in cat.roles:
        for (schema, name), table in cat.tables.items():
            if not cat.may("has_schema_privilege(%s,%s,'USAGE')", role, schema):
                continue
            for event in _EVENTS:
                if cat.writes(role, table, event):
                    touch(role, table, event, f"{event} {schema}.{name}")
        for function, (schema, name, *_rest) in cat.functions.items():
            if (cat.may("has_schema_privilege(%s,%s,'USAGE')", role, schema)
                    and cat.may("has_function_privilege(%s,%s::oid,'EXECUTE')", role, function)
                    and not cat.may("pg_get_function_result(%s::oid)='trigger'", function)):
                body(role, function, "call")
    return wrong


def test_no_trigger_or_function_reaches_past_its_callers_rights(pg_role_conn):
    conn = pg_role_conn("postgres", autocommit=True)
    wrong = _reach(_Catalogue(conn))
    assert not wrong, "\n".join(sorted(wrong))


def test_the_reach_check_finds_a_trigger_behind_a_cascade(pg_role_conn):
    conn = pg_role_conn("postgres", autocommit=True)
    conn.execute("CREATE FUNCTION production.probe_reach() RETURNS trigger LANGUAGE plpgsql "
                 "AS $$ BEGIN UPDATE production.scope_deployment SET revision=revision; RETURN NULL; END $$")
    conn.execute("CREATE TRIGGER probe_reach AFTER DELETE ON production.scope_membership "
                 "FOR EACH STATEMENT EXECUTE FUNCTION production.probe_reach()")
    wrong = _reach(_Catalogue(conn))
    assert any("probe_reach()" in line and line.startswith("sw_helper_w: DELETE identity.app_user > cascade")
               for line in wrong), "\n".join(sorted(wrong))


def test_work_order_reads_may_read_the_inspections(pg_role_conn):
    conn = pg_role_conn("sw_service_r", autocommit=True)
    assert conn.execute("SELECT ctx.production_work_order_summary(gen_random_uuid())").fetchone() == (None,)

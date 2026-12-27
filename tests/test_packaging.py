"""Packaging guarantees: translations, README accuracy and manifest provenance.

These are the checks that keep the fork honest without needing a Home
Assistant instance: strings.json is the English source and both translations
must cover every key, the README must describe the entities and the schedule
the code actually implements, and the manifest must point at the fork.
"""
import json
import os

import pytest

COMPONENT = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                         "custom_components", "enchufado")
ROOT = os.path.dirname(os.path.dirname(__file__))


def _load_json(*parts):
    with open(os.path.join(COMPONENT, *parts), encoding="utf-8") as handle:
        return json.load(handle)


def _all_keys(node, prefix=()):
    """Every leaf path of a nested dict as tuples."""
    for key, value in node.items():
        if isinstance(value, dict):
            yield from _all_keys(value, prefix + (key,))
        else:
            yield prefix + (key,)


@pytest.fixture(scope="module")
def strings():
    return _load_json("strings.json")


@pytest.fixture(scope="module")
def en():
    return _load_json("translations", "en.json")


@pytest.fixture(scope="module")
def es():
    return _load_json("translations", "es.json")


@pytest.fixture(scope="module")
def readme():
    with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as handle:
        return handle.read()


@pytest.fixture(scope="module")
def manifest():
    return _load_json("manifest.json")


# --- translations ----------------------------------------------------------


def test_translation_files_are_objects(strings, en, es):
    assert isinstance(strings, dict)
    assert isinstance(en, dict)
    assert isinstance(es, dict)


def test_en_json_covers_every_strings_key(strings, en):
    assert set(_all_keys(strings)) - set(_all_keys(en)) == set()


def test_es_json_covers_every_strings_key(strings, es):
    assert set(_all_keys(strings)) - set(_all_keys(es)) == set()


def test_config_flow_is_english_in_strings_json(strings):
    """The setup wizard must not be Spanish-only in the source."""
    assert "Contraseña" not in json.dumps(strings["config"]["step"]["user"])


def test_options_flow_strings_exist(strings, en, es):
    for lang in (strings, en, es):
        assert "init" in lang["options"]["step"]
        assert "cannot_connect" in lang["options"]["error"]


def test_reauth_strings_exist_in_every_language(strings, en, es):
    """The reauth flow is started by the coordinator: it needs its own copy."""
    for lang in (strings, en, es):
        step = lang["config"]["step"]["reauth_confirm"]
        assert step["title"]
        assert "datadis_password" in step["data"]
        assert "reauth_successful" in lang["config"]["abort"]


def test_repair_copy_points_at_the_options_flow(strings, en, es):
    """No dead-end instructions: the user must be told where to fix it."""
    for lang in (strings, en, es):
        desc = lang["issues"]["datadis_auth_failed"]["description"]
        assert "Configure" in desc or "Configurar" in desc, desc
        assert "re-add the integration" not in desc
        assert "volviendo a añadir la integración" not in desc


# --- README ----------------------------------------------------------------


def test_number_entity_id_matches_ha_generation(readme):
    # has_entity_name + device "Enchufado" → number.enchufado_facturas_a_mostrar
    assert "number.enchufado_facturas_a_mostrar" in readme
    assert "`number.facturas_a_mostrar`" not in readme


def test_schedule_documents_the_jitter(readme):
    assert "6:30" in readme
    assert "60 minutos" in readme


def test_cnmc_upload_is_disclosed(readme):
    """The CUPS is uploaded to the CNMC comparator: that must be stated."""
    assert "comparador.cnmc.gob.es" in readme
    assert "CUPS" in readme


# --- manifest --------------------------------------------------------------


def test_docs_and_tracker_point_at_the_fork(manifest):
    assert "pisolutions-es/enchufado" in manifest["documentation"]
    assert "pisolutions-es/enchufado" in manifest["issue_tracker"]
    assert manifest["codeowners"] == ["@pisolutions-es"]


def test_required_keys_still_present(manifest):
    for key in ("domain", "name", "version", "codeowners", "config_flow",
                "iot_class", "dependencies"):
        assert key in manifest
    assert manifest["domain"] == "enchufado"
    assert manifest["dependencies"] == ["recorder"]


def test_version_is_1_4_0_fork(manifest):
    assert manifest["version"] == "1.4.0-fork"


def test_shipped_dashboard_yaml_is_valid():
    import yaml

    dash_path = os.path.join(ROOT, "dashboards", "enchufado.yaml")
    assert os.path.exists(dash_path)
    with open(dash_path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    assert isinstance(data, dict)
    assert data.get("views")
    assert data["views"][0].get("sections")

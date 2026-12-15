from pathlib import Path

import pytest

from scripts.run_smoke_ci import SITES
from utils.site_config_validator import (
    WEBSITE_SMOKE_READONLY_V1,
    WEBSITE_SMOKE_V1,
    SiteConfigValidationError,
    validate_site_config,
)


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_lavetir_is_not_an_active_ci_target() -> None:
    assert "lavetir" not in SITES
    assert set(SITES) == {"mondressy", "shirees", "nafori", "monlaura", "gracins"}


@pytest.mark.parametrize("suite", [WEBSITE_SMOKE_V1, WEBSITE_SMOKE_READONLY_V1])
def test_lavetir_profile_is_explicitly_retired(suite) -> None:
    config = validate_site_config("lavetir")
    assert config["retired"] is True
    assert config["capabilities"]["suites"] == {
        WEBSITE_SMOKE_V1: False,
        WEBSITE_SMOKE_READONLY_V1: False,
    }
    with pytest.raises(SiteConfigValidationError) as exc_info:
        validate_site_config("lavetir", suite=suite)
    assert exc_info.value.category == "SITE_RETIRED"


def test_lavetir_formal_jenkins_entries_are_removed() -> None:
    assert not (PROJECT_ROOT / "Jenkinsfile.full.lavetir").exists()
    assert not (PROJECT_ROOT / "Jenkinsfile.readonly.lavetir").exists()

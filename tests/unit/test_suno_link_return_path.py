from src.api.services.suno_link import SUNO_LINK_RETURN_PATH


def test_default_return_path_is_the_app_integrations_page() -> None:
    assert SUNO_LINK_RETURN_PATH == "/app/studio/integrations"

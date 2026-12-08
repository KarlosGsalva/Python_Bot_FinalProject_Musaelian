import marketplace


def test_marketplace_package_imports() -> None:
    assert marketplace.__file__ is not None

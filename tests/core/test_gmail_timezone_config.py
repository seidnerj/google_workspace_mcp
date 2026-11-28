"""GMAIL_TIMEZONE, with GMAIL_DISPLAY_TIMEZONE read as a deprecated alias."""

import logging

import pytest

import core.config as config


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("GMAIL_TIMEZONE", raising=False)
    monkeypatch.delenv("GMAIL_DISPLAY_TIMEZONE", raising=False)
    monkeypatch.setattr(config, "_warned_deprecated_gmail_timezone", False)


def test_unset_returns_none():
    assert config.get_gmail_timezone() is None


def test_blank_returns_none(monkeypatch):
    monkeypatch.setenv("GMAIL_TIMEZONE", "  ")
    assert config.get_gmail_timezone() is None


def test_new_name_is_read_without_warning(monkeypatch, caplog):
    monkeypatch.setenv("GMAIL_TIMEZONE", " Asia/Jerusalem ")
    with caplog.at_level(logging.WARNING, logger="core.config"):
        assert config.get_gmail_timezone() == "Asia/Jerusalem"
    assert "deprecated" not in caplog.text


def test_deprecated_name_is_read_and_warns_once(monkeypatch, caplog):
    monkeypatch.setenv("GMAIL_DISPLAY_TIMEZONE", "Europe/London")
    with caplog.at_level(logging.WARNING, logger="core.config"):
        assert config.get_gmail_timezone() == "Europe/London"
        assert config.get_gmail_timezone() == "Europe/London"
    warnings = [r for r in caplog.records if "deprecated" in r.getMessage()]
    assert len(warnings) == 1
    assert "GMAIL_TIMEZONE" in warnings[0].getMessage()


def test_new_name_wins_over_deprecated_one(monkeypatch, caplog):
    monkeypatch.setenv("GMAIL_TIMEZONE", "Asia/Jerusalem")
    monkeypatch.setenv("GMAIL_DISPLAY_TIMEZONE", "Europe/London")
    with caplog.at_level(logging.WARNING, logger="core.config"):
        assert config.get_gmail_timezone() == "Asia/Jerusalem"
    assert "deprecated" not in caplog.text

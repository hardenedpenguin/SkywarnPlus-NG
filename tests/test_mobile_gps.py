"""Tests for gpsd mobile county monitoring."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from skywarnplus_ng.core.config import (
    AppConfig,
    CountyConfig,
    GeoHazardPositionConfig,
    GpsdConfig,
    NodeConfig,
)
from skywarnplus_ng.location.gpsd import GpsFix
from skywarnplus_ng.location.mobile_counties import MobileCountyService


def _mobile_config() -> AppConfig:
    return AppConfig(
        counties=[
            CountyConfig(code="TXC039", name="Brazoria County", enabled=True),
            CountyConfig(code="TXC201", name="Galveston County", enabled=True),
        ],
        asterisk={
            "enabled": True,
            "nodes": [
                NodeConfig(number=546050, counties=["TXC039", "TXC201"], gps_controlled=True),
                NodeConfig(number=546051, counties=["TXC039"], gps_controlled=False),
            ],
        },
        gpsd=GpsdConfig(enabled=True, stale_seconds=900, hysteresis_polls=1),
    )


def _fix(**overrides) -> GpsFix:
    defaults = {
        "latitude": 29.7604,
        "longitude": -95.3698,
        "mode": 3,
        "accuracy_m": 10.0,
        "fix_time": datetime.now(UTC),
    }
    defaults.update(overrides)
    return GpsFix(**defaults)


@pytest.mark.asyncio
async def test_gps_active_overrides_mobile_node_counties():
    config = _mobile_config()
    nws = AsyncMock()
    nws.resolve_forecast_zone_from_coordinates = AsyncMock(return_value=("TXZ213", "Inland Harris"))
    service = MobileCountyService(config, nws)
    config.gpsd.hysteresis_polls = 1

    with patch(
        "skywarnplus_ng.location.mobile_counties.poll_gpsd_fix", AsyncMock(return_value=_fix())
    ):
        await service.refresh()

    assert service.is_gps_active()
    assert service.get_effective_counties_for_node(546050) == {"TXZ213"}
    assert service.get_fetch_counties() == ["TXC039", "TXZ213"]
    assert service.get_nodes_for_counties(["TXZ213"]) == [546050]
    assert service.get_nodes_for_counties(["TXC039"]) == [546051]


@pytest.mark.asyncio
async def test_stale_gps_reverts_to_static_counties():
    config = _mobile_config()
    nws = AsyncMock()
    service = MobileCountyService(config, nws)
    stale_time = datetime.now(UTC) - timedelta(seconds=1200)

    with patch(
        "skywarnplus_ng.location.mobile_counties.poll_gpsd_fix",
        AsyncMock(return_value=_fix(fix_time=stale_time)),
    ):
        await service.refresh()

    assert not service.is_gps_active()
    assert service.get_effective_counties_for_node(546050) == {"TXC039", "TXC201"}
    assert service.get_fetch_counties() == ["TXC039", "TXC201"]


@pytest.mark.asyncio
async def test_hysteresis_requires_multiple_polls():
    config = _mobile_config()
    config.gpsd.hysteresis_polls = 2
    nws = AsyncMock()
    nws.resolve_forecast_zone_from_coordinates = AsyncMock(
        side_effect=[
            ("TXZ213", "Inland Harris"),
            ("TXZ213", "Inland Harris"),
            ("TXZ227", "Coastal Galveston"),
            ("TXZ227", "Coastal Galveston"),
        ]
    )
    service = MobileCountyService(config, nws)

    with patch(
        "skywarnplus_ng.location.mobile_counties.poll_gpsd_fix", AsyncMock(return_value=_fix())
    ):
        await service.refresh()
        assert service.is_gps_active()
        assert service.active_gps_county_code == "TXZ213"

        await service.refresh()
        assert service.active_gps_county_code == "TXZ213"

        await service.refresh()
        assert service.active_gps_county_code == "TXZ213"

        await service.refresh()
        assert service.active_gps_county_code == "TXZ227"


@pytest.mark.asyncio
async def test_initial_county_lock_is_immediate_with_higher_hysteresis():
    config = _mobile_config()
    config.gpsd.hysteresis_polls = 3
    nws = AsyncMock()
    nws.resolve_forecast_zone_from_coordinates = AsyncMock(return_value=("TXZ213", "Inland Harris"))
    service = MobileCountyService(config, nws)

    with patch(
        "skywarnplus_ng.location.mobile_counties.poll_gpsd_fix", AsyncMock(return_value=_fix())
    ):
        await service.refresh()

    assert service.is_gps_active()
    assert service.active_gps_county_code == "TXZ213"
    assert service.get_fetch_counties() == ["TXC039", "TXZ213"]


@pytest.mark.asyncio
async def test_get_position_uses_fresh_fix_without_county_lock():
    service = MobileCountyService(_mobile_config(), AsyncMock())
    service._last_fix = _fix()
    assert service.get_position() == (29.7604, -95.3698)
    assert not service.is_gps_active()


@pytest.mark.asyncio
async def test_gps_only_node_silent_when_inactive():
    config = AppConfig(
        counties=[],
        asterisk={
            "enabled": True,
            "nodes": [NodeConfig(number=546050, counties=None, gps_controlled=True, gps_only=True)],
        },
        gpsd=GpsdConfig(enabled=True, hysteresis_polls=1),
    )
    nws = AsyncMock()
    service = MobileCountyService(config, nws)

    with patch(
        "skywarnplus_ng.location.mobile_counties.poll_gpsd_fix", AsyncMock(return_value=None)
    ):
        await service.refresh()

    assert not service.is_gps_active()
    assert service.get_effective_counties_for_node(546050) == set()
    assert service.get_fetch_counties() == []
    assert service.get_nodes_for_counties(["TXC039"]) == []


@pytest.mark.asyncio
async def test_gps_only_inferred_from_empty_counties():
    config = AppConfig(
        counties=[CountyConfig(code="TXC039", name="Brazoria County", enabled=True)],
        asterisk={
            "enabled": True,
            "nodes": [NodeConfig(number=546050, counties=None, gps_controlled=True)],
        },
        gpsd=GpsdConfig(enabled=True, hysteresis_polls=1),
    )
    nws = AsyncMock()
    service = MobileCountyService(config, nws)

    assert service.is_gps_only_node(546050)

    with patch(
        "skywarnplus_ng.location.mobile_counties.poll_gpsd_fix", AsyncMock(return_value=None)
    ):
        await service.refresh()

    assert service.get_effective_counties_for_node(546050) == set()
    assert service.get_nodes_for_counties(["TXC039"]) == []


@pytest.mark.asyncio
async def test_gps_only_active_without_global_counties_config():
    config = AppConfig(
        counties=[],
        asterisk={
            "enabled": True,
            "nodes": [NodeConfig(number=546050, gps_controlled=True, gps_only=True)],
        },
        gpsd=GpsdConfig(enabled=True, hysteresis_polls=1),
    )
    nws = AsyncMock()
    nws.resolve_forecast_zone_from_coordinates = AsyncMock(return_value=("TXZ213", "Inland Harris"))
    service = MobileCountyService(config, nws)

    with patch(
        "skywarnplus_ng.location.mobile_counties.poll_gpsd_fix", AsyncMock(return_value=_fix())
    ):
        await service.refresh()

    assert service.is_gps_active()
    assert service.get_fetch_counties() == ["TXZ213"]
    assert service.get_nodes_for_counties(["TXZ213"]) == [546050]
    assert "TXZ213" in service.get_monitored_county_codes()


def test_gpsd_config_in_default_yaml():
    from pathlib import Path

    cfg = AppConfig.from_yaml(Path(__file__).resolve().parents[1] / "config" / "default.yaml")
    assert cfg.gpsd.enabled is False
    assert cfg.gpsd.stale_seconds == 900


@pytest.mark.asyncio
async def test_stale_gps_falls_back_to_static_lat_lon_for_zone():
    config = _mobile_config()
    config.geo_hazard_position = GeoHazardPositionConfig(
        use_gps_position=True,
        static_lat=29.42,
        static_lon=-95.26,
    )
    nws = AsyncMock()
    nws.resolve_forecast_zone_from_coordinates = AsyncMock(
        return_value=("TXZ237", "Inland Brazoria")
    )
    service = MobileCountyService(config, nws)
    stale_time = datetime.now(UTC) - timedelta(seconds=1200)

    with patch(
        "skywarnplus_ng.location.mobile_counties.poll_gpsd_fix",
        AsyncMock(return_value=_fix(fix_time=stale_time)),
    ):
        await service.refresh()

    assert service.is_gps_active()
    assert service.get_status()["position_source"] == "static"
    assert service.get_effective_counties_for_node(546050) == {"TXZ237"}
    nws.resolve_forecast_zone_from_coordinates.assert_awaited_once_with(29.42, -95.26)


@pytest.mark.asyncio
async def test_static_lat_lon_only_without_gpsd():
    config = AppConfig(
        counties=[],
        asterisk={
            "enabled": True,
            "nodes": [NodeConfig(number=546050, gps_controlled=True, gps_only=True)],
        },
        gpsd=GpsdConfig(enabled=False),
        geo_hazard_position=GeoHazardPositionConfig(
            use_gps_position=False,
            static_lat=29.42,
            static_lon=-95.26,
        ),
    )
    nws = AsyncMock()
    nws.resolve_forecast_zone_from_coordinates = AsyncMock(
        return_value=("TXZ237", "Inland Brazoria")
    )
    service = MobileCountyService(config, nws)

    await service.refresh()

    assert service.is_gps_active()
    assert service.get_status()["position_source"] == "static"
    assert service.get_fetch_counties() == ["TXZ237"]
    nws.resolve_forecast_zone_from_coordinates.assert_awaited_once_with(29.42, -95.26)


@pytest.mark.asyncio
async def test_gps_only_uses_static_when_no_fix():
    config = AppConfig(
        counties=[],
        asterisk={
            "enabled": True,
            "nodes": [NodeConfig(number=546050, gps_controlled=True, gps_only=True)],
        },
        gpsd=GpsdConfig(enabled=True, hysteresis_polls=1),
        geo_hazard_position=GeoHazardPositionConfig(
            use_gps_position=True,
            static_lat=29.42,
            static_lon=-95.26,
        ),
    )
    nws = AsyncMock()
    nws.resolve_forecast_zone_from_coordinates = AsyncMock(
        return_value=("TXZ237", "Inland Brazoria")
    )
    service = MobileCountyService(config, nws)

    with patch(
        "skywarnplus_ng.location.mobile_counties.poll_gpsd_fix", AsyncMock(return_value=None)
    ):
        await service.refresh()

    assert service.is_gps_active()
    assert service.get_status()["position_source"] == "static"
    assert service.get_fetch_counties() == ["TXZ237"]


@pytest.mark.asyncio
async def test_per_host_gpsd_independent_hysteresis_and_staleness():
    from skywarnplus_ng.core.config import RemoteGpsdConfig, RemoteHostConfig

    config = AppConfig(
        counties=[CountyConfig(code="TXC039", name="Brazoria County", enabled=True)],
        hosts={
            "crazytrain": RemoteHostConfig(
                address="10.44.0.10",
                gpsd=RemoteGpsdConfig(enabled=True, hysteresis_polls=2, stale_seconds=900),
            ),
        },
        asterisk={
            "enabled": True,
            "nodes": [
                NodeConfig(number=546051, counties=["TXC039"], gps_controlled=True),
                NodeConfig(
                    number=546055,
                    host="crazytrain",
                    counties=["TXC039"],
                    gps_controlled=True,
                ),
            ],
        },
        gpsd=GpsdConfig(enabled=True, host="127.0.0.1", hysteresis_polls=1, stale_seconds=900),
    )

    async def fake_poll(host: str, port: int, timeout: float = 5.0):
        del port, timeout
        if host == "127.0.0.1":
            return _fix(latitude=29.76, longitude=-95.37)
        if host == "10.44.0.10":
            return _fix(latitude=30.27, longitude=-97.74)
        return None

    async def fake_resolve(lat: float, lon: float):
        if abs(lat - 29.76) < 0.1:
            return ("TXZ213", "Inland Harris")
        if abs(lat - 30.27) < 0.1:
            return ("TXZ192", "Travis")
        return ("TXZ237", "Coastal Brazoria")

    nws = AsyncMock()
    nws.resolve_forecast_zone_from_coordinates = AsyncMock(side_effect=fake_resolve)
    service = MobileCountyService(config, nws)

    # Poll 1: initial lock is immediate on both sources (local -> TXZ213, crazytrain -> TXZ192)
    with patch("skywarnplus_ng.location.mobile_counties.poll_gpsd_fix", side_effect=fake_poll):
        await service.refresh()
        assert service.get_effective_counties_for_node(546051) == {"TXZ213"}
        assert service.get_effective_counties_for_node(546055) == {"TXZ192"}

    # Poll 2: both vehicles cross into new zone (29.05 -> TXZ237).
    # local has hysteresis_polls=1 -> switches immediately to TXZ237!
    # crazytrain has hysteresis_polls=2 -> stays on TXZ192 on poll 2, then switches on poll 3!
    async def fake_poll_moved(host: str, port: int, timeout: float = 5.0):
        del host, port, timeout
        return _fix(latitude=29.05, longitude=-95.45)

    with patch(
        "skywarnplus_ng.location.mobile_counties.poll_gpsd_fix", side_effect=fake_poll_moved
    ):
        await service.refresh()
        assert service.get_effective_counties_for_node(546051) == {"TXZ237"}
        assert service.get_effective_counties_for_node(546055) == {"TXZ192"}

        await service.refresh()
        assert service.get_effective_counties_for_node(546051) == {"TXZ237"}
        assert service.get_effective_counties_for_node(546055) == {"TXZ237"}
        assert service.get_effective_counties_for_host("crazytrain") == {"TXZ237"}
        assert set(service.get_fetch_counties()) == {"TXZ237"}
        assert service.get_nodes_for_counties(["TXZ237"]) == [546051, 546055]

    # Poll 4: crazytrain GPS goes stale while local stays fresh -> only crazytrain reverts!
    stale_time = datetime.now(UTC) - timedelta(seconds=1500)

    async def fake_poll_stale_remote(host: str, port: int, timeout: float = 5.0):
        del port, timeout
        if host == "127.0.0.1":
            return _fix(latitude=29.76, longitude=-95.37)
        return _fix(latitude=30.27, longitude=-97.74, fix_time=stale_time)

    with patch(
        "skywarnplus_ng.location.mobile_counties.poll_gpsd_fix",
        side_effect=fake_poll_stale_remote,
    ):
        await service.refresh()

    assert service.get_effective_counties_for_node(546051) == {"TXZ213"}
    assert service.get_effective_counties_for_node(546055) == {"TXC039"}
    status = service.get_status()
    assert status["sources"]["__local__"]["active"] is True
    assert status["sources"]["host:crazytrain"]["active"] is False


@pytest.mark.asyncio
async def test_remote_host_static_lat_lon_and_fallback_to_local_gps():
    from skywarnplus_ng.core.config import RemoteGpsdConfig, RemoteHostConfig

    config = AppConfig(
        counties=[CountyConfig(code="TXC039", name="Brazoria County", enabled=True)],
        hosts={
            "uno": RemoteHostConfig(
                address="10.44.0.2",
                gpsd=RemoteGpsdConfig(enabled=False, static_lat=29.05, static_lon=-95.45),
            ),
            "relay": RemoteHostConfig(address="10.44.0.3"),
        },
        asterisk={
            "enabled": True,
            "nodes": [
                NodeConfig(number=546054, host="uno", gps_controlled=True, gps_only=True),
                NodeConfig(number=546056, host="relay", gps_controlled=True),
            ],
        },
        gpsd=GpsdConfig(enabled=False),
        geo_hazard_position=GeoHazardPositionConfig(
            use_gps_position=False,
            static_lat=29.76,
            static_lon=-95.37,
        ),
    )

    async def fake_resolve(lat: float, lon: float):
        del lon
        return ("TXZ237", "Coastal Brazoria") if lat < 29.5 else ("TXZ213", "Inland Harris")

    nws = AsyncMock()
    nws.resolve_forecast_zone_from_coordinates = AsyncMock(side_effect=fake_resolve)
    service = MobileCountyService(config, nws)

    await service.refresh()

    # uno uses its own static coordinates; relay has no host gpsd so it inherits __local__
    assert service.get_effective_counties_for_node(546054) == {"TXZ237"}
    assert service.get_effective_counties_for_node(546056) == {"TXZ213"}
    assert service.get_node_gps_status(546054)["source"] == "host:uno"
    assert service.get_node_gps_status(546056)["source"] == "__local__"

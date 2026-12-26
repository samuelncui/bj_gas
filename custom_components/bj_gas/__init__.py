import logging
import asyncio
import async_timeout
import homeassistant.util.dt as dt_util
from homeassistant.helpers.event import async_track_point_in_utc_time
from datetime import timedelta
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers import discovery
from homeassistant.core import HomeAssistant
from .gas import GASData, AuthFailed, InvalidData
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

UPDATE_INTERVAL = timedelta(hours=1)


async def async_setup(hass: HomeAssistant, hass_config):
    config = hass_config[DOMAIN]
    coordinator = BJRQCorrdinator(hass, config)
    hass.data[DOMAIN] = coordinator

    # 网络类失败的重试退避计数（认证类失败不走退避，见下）
    retry_count = {"n": 0}

    def _schedule_retry(delay_seconds):
        async_track_point_in_utc_time(
            hass, async_load_entities, dt_util.utcnow() + timedelta(seconds=delay_seconds))

    async def async_load_entities(now):
        try:
            await coordinator.async_refresh()
        except AuthFailed as e:
            # 认证/登录失败（凭据失效、服务端风控锁 IP 等）：重试无意义，
            # 高频重试会触发服务端风控（2026-12-27 事故：30 秒重试风暴 11412 次致 ip is locked），
            # 改为 1 小时低频重试，凭据修复或风控解除后 1 小时内自动恢复
            _LOGGER.error(f"{e}, login failed, retry after 1 hour (avoid server risk control)")
            _schedule_retry(3600)
            return
        except Exception:
            # 网络抖动等非认证失败：指数退避 30s → 1min → 2min … 上限 15min，成功后重置
            retry_count["n"] += 1
            delay = min(30 * (2 ** (retry_count["n"] - 1)), 900)
            _LOGGER.error(f"Failed to update data, retry after {delay} seconds (attempt {retry_count['n']})")
            _schedule_retry(delay)
            return

        if not coordinator.last_update_success:
            # 刷新未抛异常但未标记成功（罕见）：按退避重试
            retry_count["n"] += 1
            delay = min(30 * (2 ** (retry_count["n"] - 1)), 900)
            _schedule_retry(delay)
            return

        retry_count["n"] = 0
        _LOGGER.debug("Successful to update data, now loading entities")
        hass.async_create_task(discovery.async_load_platform(
            hass, "sensor", DOMAIN, config, hass_config))

    async_track_point_in_utc_time(hass, async_load_entities, dt_util.utcnow())
    return True


class BJRQCorrdinator(DataUpdateCoordinator):
    def __init__(self, hass, login):
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL
        )
        self._hass = hass
        session = async_create_clientsession(hass)
        self._gas = GASData(session, login)

    async def _async_update_data(self):
        async with async_timeout.timeout(60):
            data = await self._gas.async_get_data()
            if not data:
                raise UpdateFailed("Failed to data update")
            return data

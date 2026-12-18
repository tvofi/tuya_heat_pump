"""DataUpdateCoordinator for Tuya Heatpump."""
from __future__ import annotations
import logging
import re
import time
import hmac
import hashlib
import requests
import json
import asyncio
import threading
from datetime import datetime, timedelta
from typing import Any
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import DeviceInfo
from .const import (
    CONF_CACHED_MODEL_ID,
    CONF_CACHED_MODEL_DEVICE_ID,
    CONF_CACHED_DEVICE_NAME,
    DOMAIN,
    DEFAULT_SCAN_INTERVAL,
    CONF_SCAN_INTERVAL,
    REGIONS,
    TOKEN_PATH,
    DEVICE_DATA_PATH,
    DEVICE_COMMAND_PATH,
    CONF_ACCESS_ID,
    CONF_ACCESS_KEY,
    CONF_DEVICE_ID,
    CONF_REGION,
    CONF_CONNECTION_TYPE,
    CONF_IP,
    CONF_LOCAL_KEY,
    CONF_PROTOCOL,
    ERROR_AUTH,
    ERROR_CONN,
    DEFAULT_NAME,
    DEFAULT_MANUFACTURER,
    DEFAULT_MODEL,
    CONF_USER_CODE,
    CONF_CACHED_ACCESS_TOKEN,
    CONF_CACHED_TOKEN_EXPIRES_AT,
    CONF_CACHED_MODEL_SCHEMA,
    CONF_AUTO_DISCOVERY,
    DEFAULT_AUTO_DISCOVERY,
    CONF_DEFROST_ENTITY,
    CONF_OFFLINE_TIMEOUT,
    CONF_MQTT_ALLOW_CHATTY,
    CONF_MQTT_DISABLED_CHATTY,
    MQTT_SAFETY_POLL_MINUTES,
)
import tinytuya
from .online_tracker import OnlineTracker
from .model_loader import load_model_mapping, async_load_model_mapping
from .raw_codec import encode_raw_field
from .conversion import Conversion
from .defrost import (
    SOURCE_ENTITY,
    SOURCE_HEURISTIC,
    DefrostDetector,
    external_state,
)
from .config_fingerprint import CACHE_ONLY_KEYS, config_fingerprint
from .discovery import (
    ENTITY_CATEGORIES,
    build_discovered_mapping,
    compact_schema,
    count_entities,
    parse_device_schema,
    schema_from_cache,
    unmapped_codes,
)

_LOGGER = logging.getLogger(__name__)

def make_api_request(url: str, headers: dict, method: str = "GET", data: dict = None) -> requests.Response:
    """Make API request."""
    try:
        if method == "POST":
            response = requests.post(url, headers=headers, json=data, timeout=10)
        else:
            response = requests.get(url, headers=headers, timeout=10)
        return response
    except requests.exceptions.Timeout:
        _LOGGER.error("Request timeout for %s", url)
        raise
    except requests.exceptions.RequestException as err:
        _LOGGER.error("Request error for %s: %s", url, err)
        raise


class TuyaScaleDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching Tuya Heatpump data with Instant Updates."""

    def __init__(
        self, hass: HomeAssistant, config_entry: ConfigEntry, *, start_local: bool = True,
    ) -> None:
        """Initialize the coordinator.

        start_local=False (config-flow validation) skips opening the
        persistent local socket and its background tasks: validation only
        needs the cloud model lookup, and a second LAN session competes
        with the one the flow itself opens on single-session devices."""
        self.connection_type = config_entry.data.get(CONF_CONNECTION_TYPE, "cloud")
       
        if self.connection_type == "cloud":
            scan_interval = timedelta(
                minutes=config_entry.options.get(
                    CONF_SCAN_INTERVAL,
                    config_entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
                )
            )
        else:
            scan_interval = None
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=scan_interval,
        )
       
        self.config_entry = config_entry
        self.device_id = config_entry.data[CONF_DEVICE_ID]
        self.device_name = DEFAULT_NAME
        self.is_online = True
        self._previous_online = True
        # Cloud/MQTT/local "last seen" tracking and the online decision (see
        # online_tracker.py). Tuya's own `online` flag is not trusted, and a
        # quiet device is not offline just because nothing changed.
        self.online = OnlineTracker(
            override_minutes=config_entry.options.get(CONF_OFFLINE_TIMEOUT, 0),
            poll_interval_s=scan_interval.total_seconds() if scan_interval else 180,
        )
        # Can the cloud API be reached? Not reaching it does not mean the
        # device is offline (quota used up, internet outage, ...).
        self.cloud_reachable = True
        # The cloud answered with a quota error (Tuya IoT Core trial used up).
        # Setup still goes ahead, so the user can switch to local mode.
        self.quota_exhausted = False
        self._online_timer_unsub = None
        self.model_id = None
        self.model_mapping = None
        self.dp_mapping = {}
        # --- Live register discovery (see discovery.py) ---------------------
        # device_schema: {dp_id: property} parsed from the Tuya thing model
        # (cloud) or restored from the entry cache. Empty when neither is
        # available (then discovery falls back to typing live values).
        # discovered_mapping: the entity configs generated for DPs the
        # static model file does not cover; merged into model_mapping by
        # apply_discovery() once the first refresh has shown what the
        # device really reports.
        self.device_schema: dict[int, dict] = {}
        self.discovered_mapping: dict[str, dict] = {}
        self.discovery_enabled = bool(
            config_entry.options.get(
                CONF_AUTO_DISCOVERY,
                config_entry.data.get(CONF_AUTO_DISCOVERY, DEFAULT_AUTO_DISCOVERY),
            )
        )
        # Defrost state (defrost.py). An entity chosen in the options
        # overrides the model's heuristic; the detector is built lazily
        # from model_mapping["defrost_detection"] once the model is known.
        self.defrost_entity_id: str | None = (
            config_entry.options.get(CONF_DEFROST_ENTITY) or None
        )
        self._defrost_detector: DefrostDetector | None = None
        # --- MQTT (tuya_sharing) — tamamen opsiyonel, bkz. sharing_mqtt.py.
        # CONF_USER_CODE config_entry.data'da yoksa (mevcut tüm entry'ler
        # için durum bu) aşağıdakiler hiç kullanılmaz, davranış hiç
        # değişmez. self._pre_mqtt_update_interval, MQTT aktifken
        # duraklatılan periyodik poll'un eski değerini saklamak için.
        self.sharing_mqtt = None
        self._pre_mqtt_update_interval = None
        self._mqtt_safety_unsub = None
        self._last_mqtt_trigger_refresh = 0.0
        self._chatty_dropped = False
        # Set by cancel_background_tasks: a background MQTT start that is
        # still running stands down.
        self._shutting_down = False
        # The configuration this coordinator was built from, minus the
        # cache-only keys (token cache, model cache, MQTT token). The
        # update listener in __init__.py reloads only when the entry's
        # fingerprint differs from this — so cache writes (token refresh
        # every ~2 h, model cache) never reload, and a real settings change
        # is never swallowed (this replaced a one-shot skip flag that
        # several writers shared).
        self.applied_config = config_fingerprint(config_entry)
        # Raw DP → code cache. Filled from live properties in cloud mode
        # (every raw-type DP is registered by dp_id). Also populated from
        # any `raw_source` fields in the model mapping for local mode.
        # Sensor entities use this to resolve their raw source when the
        # model file doesn't specify `raw_source` explicitly.
        self.raw_code_by_dp_id = {}
        # Serializes raw-field writes: a read-modify-write on a raw DP
        # (fetch current payload → patch one field → send whole payload
        # back) must not race with another write to a different field
        # of the SAME raw DP, or one write can clobber the other's byte
        # patch. A single lock across all raw DPs is simpler than one
        # per dp_id and writes are infrequent enough that the extra
        # serialization has no practical cost.
        self._raw_write_lock = asyncio.Lock()
        # Temperature sensor calibration offsets (Home Assistant side).
        # Keyed by the sensor's model dict key; read by the sensor
        # entities and written by the calibration Number entities so the
        # user can correct a probe that reads a little high or low
        # without any device write. Survives reloads/restarts because the
        # Number entities are RestoreEntity-backed and re-publish their
        # value here on setup.
        self._sensor_offsets: dict[str, float] = {}
        self._listener_task = None
        self._heartbeat_task = None
        self._fallback_poll_task = None
        self._start_listener_task = None
        # Shutdown state (see async_close_local).
        self._closing = False
        self._local_closed = False
        # code -> the debounce task currently handing its value to the device
        self._sending_codes: dict[str, asyncio.Task] = {}
        # Debounce için (local)
        self._pending_commands = {}  # code → (value, task)
        self._debounce_delay = 1.0   # 1 saniye
        # Son gönderilen değer cache (geri alma sorunu için)
        self._sent_value_cache = {}  # code → (value, timestamp)
        self._cache_timeout = 8.0    # 8 saniye
        # Local mode: when the schema (or model file) knows DP ids the
        # device never included in status(), ask for them explicitly with
        # updatedps() — but not on every poll.
        self._last_dp_request = 0.0
        self._DP_REQUEST_INTERVAL = 300.0

        self.device_info = DeviceInfo(
            identifiers={(DOMAIN, self.device_id)},
            name=self.device_name,
            manufacturer=DEFAULT_MANUFACTURER,
            model=DEFAULT_MODEL,
        )

        # Cloud kimlik bilgileri - her iki modda da tutuluyor (local'da model ID için gerekli)
        self.access_id = config_entry.data.get(CONF_ACCESS_ID)
        self.access_key = config_entry.data.get(CONF_ACCESS_KEY)
        self.region = config_entry.data.get(CONF_REGION)
        self.api_endpoint = REGIONS.get(self.region)

        self.access_token = None
        # Tuya access_token ~2 saatte bir expire oluyor (tipik olarak
        # 7200sn). Önceden sadece periyodik poll'daki 401/"token invalid"
        # hatası yakalanınca access_token = None yapılıp yenileniyordu —
        # bu da token'ın SADECE poll çalışırken kendini iyileştirmesi
        # anlamına geliyordu. MQTT-sufficient cihazlarda poll tamamen
        # duraklatıldığı için (bkz. _mqtt_set_active) token 2 saat sonra
        # sessizce bayatlıyor ve send_command() (ki bu poll'dan bağımsız,
        # ne zaman kullanıcı bir switch/number değiştirse çalışır) bunu
        # hiç fark etmeden başarısız oluyordu. Artık expiry'yi burada,
        # tek yerde takip ediyoruz — hem poll hem send_command hem de
        # her ikisi de aynı _get_token()'ı çağırdığı için otomatik
        # düzeliyor.
        self._token_expires_at = 0.0

        # entry.data'da hâlâ geçerli bir cache'lenmiş token varsa yükle
        # (bkz. issue #77 — CONF_CACHED_ACCESS_TOKEN tanımı). Böylece
        # async_setup_entry retry'larında (her retry'da coordinator
        # sıfırdan oluşturuluyor) veya HA restart'ında, hâlâ geçerli
        # bir token varken bile _get_token()'ın onu network'ten yeniden
        # alması gerekmiyor — bu da SETUP_TIMEOUT bütçesinden 10-20sn
        # tasarruf sağlıyor.
        cached_token = config_entry.data.get(CONF_CACHED_ACCESS_TOKEN)
        cached_expires_at = config_entry.data.get(CONF_CACHED_TOKEN_EXPIRES_AT, 0.0)
        if cached_token and time.time() < cached_expires_at:
            self.access_token = cached_token
            self._token_expires_at = cached_expires_at

        if self.connection_type == "cloud":
            pass

        else:
            # Local mod: Cloud credentials'ları da sakla (model ID için gerekli)
            self.ip = config_entry.data[CONF_IP]
            self.local_key = config_entry.data[CONF_LOCAL_KEY]
            self.protocol = float(config_entry.data.get(CONF_PROTOCOL, "3.4"))
            # tinytuya'nın kalıcı soketi thread-safe değil. status()/
            # receive()/heartbeat()/set_value() hepsi async_add_executor_job
            # ile ayrı thread'lerde çalışıyor (listener loop, heartbeat loop,
            # periyodik poll, debounce'lı yazma) — bu kilit olmadan ikisi
            # aynı anda soketi kullanırsa cevap karışıp "No dps in status
            # response" gibi hatalara yol açıyor. Tüm local_device.* erişimi
            # bu kilit üzerinden (_local_status/_local_receive/vb.) geçmeli.
            #
            # ÖNEMLİ: kilit TIMEOUT'LU alınıyor (bkz. _LOCK_ACQUIRE_TIMEOUT).
            # tinytuya'nın receive()/status() çağrıları, cihaz offline'dayken
            # BAZEN kendi timeout ayarlarına rağmen sonsuza kadar takılabiliyor
            # — bu tinytuya'nın bilinen bir davranışı (bkz. jasonacox/tinytuya
            # ve make-all/tuya-local issue tracker'larındaki "receive() hangs
            # when device offline" raporları; bir vakada HA core'da segfault'a
            # bile yol açmış). Düz `with lock:` kullansaydık, _listen_loop'un
            # donmuş bir receive() çağrısı kilidi sonsuza dek tutar, sonra
            # status()/set_value() gibi HER ŞEY de aynı kilidi bekleyip
            # sonsuza dek takılır — HAOS açılışının "tuya_heat_pump'ta
            # takılması" tam olarak bu senaryo olabilir. Timeout'lu almak
            # donmuş executor thread'ini kurtarmaz (tinytuya'nın kendi
            # sorunu, Python'dan zorla iptal edilemez) ama YENİ çağrıların
            # o thread'in peşine takılıp aynı kaderi paylaşmasını engeller.
            self._local_socket_lock = threading.Lock()
            # A pending write makes receive()/heartbeat() step aside. Without
            # this, on a slow/lossy device the two background loops starve
            # set_value() of the shared lock and the write is dropped.
            self._write_pending = threading.Event()
            self.local_device = None
            if start_local:
                try:
                    try:
                        self.local_device = tinytuya.Device(
                            dev_id=self.device_id,
                            address=self.ip,
                            local_key=self.local_key,
                            version=self.protocol,
                            persist=True,
                            # Cihaz kapalı/erişilemezken TCP bağlantı denemesi
                            # işletim sisteminin varsayılan (genelde 20-60+
                            # saniye) timeout'unu bekleyebiliyor — bu da HA'nın
                            # "Waiting for integrations to complete setup" ile
                            # uzun süre takılmasına yol açıyor. Kısa bir
                            # bağlantı timeout'u ile cihaz kapalıyken hata
                            # hızlı gelir, HA'nın kendi retry/backoff mekanizması
                            # normal hızında işler.
                            connection_timeout=3,
                        )
                    except TypeError:
                        # Bu tinytuya sürümü connection_timeout kwarg'ını
                        # desteklemiyor — onsuz devam et (eski davranış).
                        self.local_device = tinytuya.Device(
                            dev_id=self.device_id,
                            address=self.ip,
                            local_key=self.local_key,
                            version=self.protocol,
                            persist=True,
                        )
                    self.local_device.set_socketPersistent(True)
                    self.local_device.set_socketNODELAY(True)
                    # Kısa bir okuma timeout'u: _listen_loop sürekli receive()
                    # çağırıyor ve bunu _local_socket_lock altında yapıyor.
                    # tinytuya'nın varsayılan timeout'u birkaç saniye olabilir —
                    # veri gelmediğinde receive() o süre boyunca kilidi elinde
                    # tutar, bu da status()/set_value() çağrılarını gereksiz
                    # bekletir. Kısa timeout, kilidi sık sık bırakıp diğer
                    # çağrılara fırsat vermesini sağlıyor.
                    try:
                        self.local_device.set_socketTimeout(1)
                    except Exception:
                        pass  # bu tinytuya sürümünde yoksa sessizce geç
                    # tinytuya waits 5 s between reconnect attempts by default;
                    # 1 s recovers faster after a short network drop (the
                    # heartbeat below is what notices the drop).
                    try:
                        self.local_device.set_socketRetryDelay(1)
                    except Exception:
                        pass  # bu tinytuya sürümünde yoksa sessizce geç
                    _LOGGER.info("Local Tuya device initialized (Persistent Mode + NoDelay): %s", self.device_id)
               
                    self._start_listener_task = self.hass.loop.create_task(
                        self._async_start_listener()
                    )
               
                except Exception as err:
                    _LOGGER.error("Failed to initialize TinyTuya device: %s", err)
                    self.local_device = None

    # ============================================================================
    # YARDIMCI METODLAR
    # ============================================================================

    def _build_dp_mapping(self):
        """model_mapping'den dp_mapping dict'ini oluştur."""
        self.dp_mapping = {}
        for entity_type in ['sensors', 'binary_sensors', 'switches', 'numbers', 'selects', 'texts']:
            for code, config in self.model_mapping.get(entity_type, {}).items():
                if 'dp_id' not in config:
                    continue
                # Raw-field sensor'lar (birden fazlası aynı dp_id'yi paylaşır)
                # coordinator.data içinde raw_source code'u ile saklanmalı.
                raw_source = config.get('raw_source')
                if raw_source is not None:
                    self.dp_mapping[config['dp_id']] = raw_source
                    self.raw_code_by_dp_id[config['dp_id']] = raw_source
                    continue
                # Use the real Tuya code (a model file may give an entity
                # a different dict key than the DP code it reads).
                self.dp_mapping[config['dp_id']] = config.get('code', code)
        # Schema-known DPs the model file does not mention: map them to
        # their real Tuya code so local (LAN) status frames use the same
        # keys as cloud properties, and raw ones become resolvable for
        # raw-field entities. Static definitions always win.
        if self.discovery_enabled:
            for dp_id, prop in self.device_schema.items():
                if dp_id in self.dp_mapping:
                    continue
                self.dp_mapping[dp_id] = prop["code"]
                if prop.get("type") == "raw":
                    self.raw_code_by_dp_id.setdefault(dp_id, prop["code"])
        _LOGGER.info("dp_mapping oluşturuldu - %d DP tanımlı", len(self.dp_mapping))

    def _set_device_schema(self, schema: dict[int, dict]) -> None:
        self.device_schema = schema or {}
        if self.device_schema:
            _LOGGER.info(
                "Device schema available: %d data points (%d writable)",
                len(self.device_schema),
                sum(1 for p in self.device_schema.values() if p.get("access") in ("rw", "wr")),
            )

    def apply_discovery(self) -> None:
        """Merge auto-discovered entity configs into model_mapping.

        Called from __init__.py after the first refresh (so live data is
        known) and BEFORE the entity platforms are set up. Builds a NEW
        mapping dict instead of mutating model_mapping in place: the
        static mapping object comes from model_loader's module-level
        cache and is shared by every entry using the same model file.
        """
        if not self.discovery_enabled or not self.model_mapping:
            self.discovered_mapping = {}
            return
        static_mapping = self.model_mapping
        self.discovered_mapping = build_discovered_mapping(
            self.device_schema, self.data, static_mapping
        )
        added = count_entities(self.discovered_mapping)
        if not added:
            _LOGGER.info("Register discovery: every reported data point is already mapped")
            return
        merged = dict(static_mapping)
        for category in ENTITY_CATEGORIES:
            merged[category] = {
                **(static_mapping.get(category) or {}),
                **self.discovered_mapping.get(category, {}),
            }
        self.model_mapping = merged
        self._build_dp_mapping()
        _LOGGER.info(
            "Register discovery: %d extra entities from unmapped data points (%s)",
            added,
            ", ".join(
                f"{category}={len(items)}"
                for category, items in self.discovered_mapping.items()
                if items
            ),
        )

    @property
    def unmapped_dp_codes(self) -> list[str]:
        """Codes the device reports that no entity (static or discovered)
        reads. Exposed in diagnostics."""
        return unmapped_codes(self.data, self.model_mapping or {})

    def _persist_entry_data(self, **fields: Any) -> None:
        """entry.data'ya kalıcı yardımcı veri (token cache, model cache) yazar.

        config_flow.py'deki validate_input, kurulumu doğrularken gerçek
        bir ConfigEntry HENÜZ OLUŞMADAN coordinator'ı ayağa kaldırıyor ve
        yerine sadece .data/.options taşıyan bir vekil nesne veriyor.
        HA'nın async_update_entry'si böyle bir nesneyi tanımıyor
        (entry_id yok -> AttributeError; olsa bile UnknownEntry), bu
        yüzden yazma denemesi _get_token()'ın genel except'ine düşüyor ve
        GEÇERLİ kimlik bilgileriyle yapılan yeni cloud kurulumları bile
        formda "cannot_connect" olarak başarısız görünüyordu. Gerçek bir
        entry yoksa sessizce atlıyoruz — persist etmek sadece bir hız
        optimizasyonu, kurulumun doğrulanmasıyla ilgisi yok.
        """
        entry_id = getattr(self.config_entry, "entry_id", None)
        if entry_id is None:
            _LOGGER.debug(
                "Kalıcı yazma atlandı: henüz gerçek bir config entry yok "
                "(kurulum doğrulaması). Alanlar: %s", list(fields)
            )
            return

        # Nesne referansı yerine registry'den TAZE entry çekiyoruz: entry
        # bu arada güncellenmiş (örn. MQTT token yenilemesi) olabilir.
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None:
            _LOGGER.debug(
                "Kalıcı yazma atlandı: entry (%s) artık mevcut değil.", entry_id
            )
            return

        # Cache-only keys: excluded from config_fingerprint, so the update
        # listener does not reload for this write. A key missing from
        # CACHE_ONLY_KEYS would make every start reload once more.
        unknown = set(fields) - CACHE_ONLY_KEYS
        if unknown:
            _LOGGER.warning(
                "Persisting non-cache keys %s: add them to CACHE_ONLY_KEYS", sorted(unknown)
            )
        self.hass.config_entries.async_update_entry(
            entry, data={**entry.data, **fields}
        )

    async def _async_request_hidden_dps(self, data: dict) -> None:
        """Local mode: ask the device for every known DP id (model file or
        cloud schema) that has not shown up in any status frame yet.

        Tuya devices answer status() with the DPs they consider
        "reportable"; settings, counters and raw blobs are often left
        out until explicitly requested. Throttled so a DP the device
        simply does not have does not cause a request storm."""
        if not self.local_device or not self.dp_mapping:
            return
        now = time.time()
        if now - self._last_dp_request < self._DP_REQUEST_INTERVAL:
            return
        missing = sorted(
            dp_id for dp_id, code in self.dp_mapping.items() if code not in (data or {})
        )
        if not missing:
            return
        self._last_dp_request = now
        try:
            await self.hass.async_add_executor_job(self._local_request_dps, missing)
            _LOGGER.debug("Requested %d hidden DPs from device: %s", len(missing), missing)
        except Exception as err:  # never let this break the poll
            _LOGGER.debug("updatedps(%s) failed: %s", missing, err)

    def _pending_raw_dp_ids(self) -> list[int]:
        """Model'de tanımlı raw dp_id'lerden, henüz self.data içinde
        karşılığı olmayanları döndürür. Local (LAN) bağlantıda bazı
        cihazlar büyük raw DP'leri normal status() çağrısına dahil
        etmiyor — bu liste, tinytuya'nın updatedps() ile açıkça talep
        edilmesi gereken DP'leri belirlemek için kullanılıyor."""
        if not self.raw_code_by_dp_id:
            return []
        data = self.data or {}
        return [
            dp_id for dp_id, code in self.raw_code_by_dp_id.items()
            if code not in data
        ]

    def dp_known(self, config: dict) -> bool:
        """True when the device's own Tuya schema knows this entity's DP.

        The cloud shadow (and local status frames) carry only DPs the
        device has (re)reported lately: a rarely-changed setting can fall
        out of coordinator.data — and out of the Tuya app's panel — while
        the unit still fully supports the register (Rotenso Windmi dp 110
        night_mode: last reported 2026-06-20, gone by Oct 2026). Entities
        for DPs the schema knows stay available (state unknown) so they
        come back with the next report; for a writable DP the write itself
        is what makes the device report it again.

        Only the schema qualifies — the model file alone does not, because
        generic mappings list many DPs a given unit may not have. Raw-field
        entities are excluded too: they decode a payload DP that must be
        present for the value to mean anything."""
        if not isinstance(config, dict) or "field_index" in config:
            return False
        # Model files can vouch for a DP themselves when the schema is not
        # available (discovery off, schema fetch failed).
        if config.get("always_available") and config.get("dp_id") is not None:
            return True
        dp_id = config.get("dp_id")
        return dp_id is not None and dp_id in (self.device_schema or {})

    # ============================================================================
    # LOCAL LISTENER
    # ============================================================================

    _LOCK_ACQUIRE_TIMEOUT = 10  # upstream #106: 4 s was too short under load
    # Local mode has no periodic HA poll (_listen_loop only sees DPs the
    # device pushes). A DP the device changes on its own without pushing
    # would stay stale indefinitely; _fallback_poll_loop refreshes on
    # this interval regardless of push behaviour.
    _FALLBACK_POLL_INTERVAL = 60

    def _local_status(self):
        """Locked wrapper around local_device.status()."""
        if not self._local_socket_lock.acquire(timeout=self._LOCK_ACQUIRE_TIMEOUT):
            raise TimeoutError(
                "Local socket lock alınamadı (muhtemelen donmuş bir "
                "receive()/status() çağrısı meşgul tutuyor)"
            )
        try:
            self._raise_if_closed()
            return self.local_device.status()
        finally:
            self._local_socket_lock.release()

    @staticmethod
    def _describe_local_failure(status) -> str:
        """Short description of a status() result that carried no 'dps'."""
        if not status:
            return "empty response"
        if isinstance(status, dict):
            err = status.get("Err")
            msg = status.get("Error")
            if err or msg:
                return f"Err {err}: {msg}"
            return "keys: " + ", ".join(sorted(str(k) for k in status))[:120]
        return type(status).__name__

    def _local_receive(self):
        """Locked wrapper around local_device.receive()."""
        if self._write_pending.is_set():
            time.sleep(0.3)
            return None
        if not self._local_socket_lock.acquire(timeout=self._LOCK_ACQUIRE_TIMEOUT):
            raise TimeoutError("Local socket lock alınamadı (receive)")
        try:
            self._raise_if_closed()
            return self.local_device.receive()
        finally:
            self._local_socket_lock.release()

    def _local_heartbeat(self):
        """Locked wrapper around local_device.heartbeat().

        nowait=False on purpose: with the default (fire-and-forget) a
        socket that died silently at the TCP level keeps "succeeding"
        because sendall() only fills the kernel buffer, and the drop goes
        unnoticed until the OS times it out (minutes to hours). Waiting
        for the reply makes tinytuya close and reconnect the socket when
        no answer arrives within the 1 s socket timeout, so a dropped
        connection recovers within one heartbeat round."""
        if self._write_pending.is_set():
            return None
        if not self._local_socket_lock.acquire(timeout=self._LOCK_ACQUIRE_TIMEOUT):
            raise TimeoutError("Local socket lock alınamadı (heartbeat)")
        try:
            self._raise_if_closed()
            return self.local_device.heartbeat(nowait=False)
        finally:
            self._local_socket_lock.release()

    def _local_request_dps(self, dp_ids: list[int]):
        """Locked wrapper around local_device.updatedps(): asks the device
        to (re)send specific DP ids. Devices only include a subset of DPs
        in a plain status() frame; the rest are pushed on request and
        arrive through _listen_loop like any other update."""
        if not self._local_socket_lock.acquire(timeout=self._LOCK_ACQUIRE_TIMEOUT):
            raise TimeoutError("Local socket lock alınamadı (updatedps)")
        try:
            self._raise_if_closed()
            return self.local_device.updatedps(dp_ids)
        finally:
            self._local_socket_lock.release()

    def _local_set_value(self, dp_id, value):
        """Locked wrapper around local_device.set_value()."""
        self._write_pending.set()
        try:
            # A second write finishing clears the flag early; harmless,
            # writes are debounced per code. Longer wait than the 4 s of
            # the background calls because a write must not be dropped.
            if not self._local_socket_lock.acquire(timeout=self._SET_VALUE_LOCK_WAIT):
                raise TimeoutError(f"Local socket lock alınamadı (set_value dp {dp_id})")
            try:
                self._raise_if_closed()
                return self.local_device.set_value(dp_id, value)
            finally:
                self._local_socket_lock.release()
        finally:
            self._write_pending.clear()

    def _raise_if_closed(self) -> None:
        """Called inside every locked wrapper: once the socket is closed, a
        late executor job must not reconnect it (tinytuya reconnects a
        persistent device on use)."""
        if self._local_closed:
            raise ConnectionError("Local connection closed")

    def _local_close(self) -> None:
        """Close the persistent socket under the socket lock, so no
        receive()/set_value() is inside tinytuya while it closes."""
        acquired = self._local_socket_lock.acquire(timeout=self._LOCK_ACQUIRE_TIMEOUT)
        try:
            self._local_closed = True
            if self.local_device is not None:
                self.local_device.close()
        finally:
            if acquired:
                self._local_socket_lock.release()

    def cancel_background_tasks(self) -> None:
        """Cancel the local listener/heartbeat/fallback-poll tasks.

        They are started from __init__ (local mode), before setup has
        even reached the first refresh. When setup fails, HA retries with
        a brand-new coordinator while the failed attempt's tasks keep
        running, each holding its own socket to the device; over a long
        outage they pile up. Call on any setup failure and on unload."""
        self._shutting_down = True
        self._mqtt_cancel_safety_poll()
        for task in (
            self._start_listener_task,
            self._listener_task,
            self._heartbeat_task,
            self._fallback_poll_task,
        ):
            if task is not None and not task.done():
                task.cancel()
        # Debounced writes still waiting must not fire on a coordinator
        # that has been unloaded or replaced (async_close_local flushes
        # them first on a normal unload).
        for _value, task in list(self._pending_commands.values()):
            if not task.done():
                task.cancel()
        self._pending_commands.clear()

    async def async_close_local(self) -> None:
        """Shut down the local connection: send debounced writes still
        waiting (so a change made just before a reload is not lost), stop
        the background tasks and close the persistent socket. Safe in
        cloud mode and when called more than once."""
        # New writes are refused from here on (send_command returns False).
        self._closing = True
        if self.connection_type != "cloud" and getattr(self, "local_device", None):
            in_flight = []
            flushes = []
            for code, (value, task) in list(self._pending_commands.items()):
                if task.done():
                    continue
                if self._sending_codes.get(code) is task:
                    # Already handed to the device: wait for it, don't resend.
                    in_flight.append(task)
                    continue
                task.cancel()
                dp_id = next((d for d, c in self.dp_mapping.items() if c == code), None)
                if dp_id is None:
                    _LOGGER.warning("Pending write %s = %s dropped on shutdown: unknown DP", code, value)
                    continue
                flushes.append(self._async_flush_write(code, dp_id, value))
            if flushes or in_flight:
                # One overall deadline: a flush may first wait up to
                # _FLUSH_PREV_WAIT for an older write of its code, then
                # set_value may wait up to 10 s for the socket lock.
                futures = [asyncio.ensure_future(f) for f in flushes]
                _done, pending = await asyncio.wait(
                    futures + in_flight,
                    timeout=self._FLUSH_PREV_WAIT + self._SET_VALUE_LOCK_WAIT + 2,
                )
                # Flushes still running past the deadline would only hit
                # the closed socket; cancel them instead of orphaning them.
                for fut in pending:
                    if fut in futures:
                        fut.cancel()
        self.cancel_background_tasks()
        if getattr(self, "local_device", None) is not None:
            try:
                await self.hass.async_add_executor_job(self._local_close)
            except Exception:  # best effort; GC closes it otherwise
                pass
            self.local_device = None

    _FLUSH_PREV_WAIT = 2
    # How long _local_set_value waits for the socket lock.
    _SET_VALUE_LOCK_WAIT = 10

    async def _async_wait_previous_send(self, code: str, timeout: float = 12) -> None:
        """Wait (by default bounded by set_value's own lock timeout) for a
        write of this code that is already being handed to the device."""
        prev = self._sending_codes.get(code)
        if prev is not None and prev is not asyncio.current_task() and not prev.done():
            await asyncio.wait({prev}, timeout=timeout)

    async def _async_flush_write(self, code: str, dp_id: int, value: Any) -> None:
        # Short wait at shutdown: the flush must still fit the deadline.
        # Trade-off: if the older write is still blocked on the socket lock
        # after this, both contend for it and either may land last.
        await self._async_wait_previous_send(code, timeout=self._FLUSH_PREV_WAIT)
        try:
            await self.hass.async_add_executor_job(self._local_set_value, dp_id, value)
            _LOGGER.info("Flushed pending write on shutdown: %s = %s", code, value)
        except Exception as err:
            _LOGGER.warning("Pending write %s = %s lost on shutdown: %s", code, value, err)

    async def _async_start_listener(self):
        """Start the background listener for instant updates.

        Does NOT call self.async_refresh() here — __init__.py already
        triggers the coordinator's one official first refresh via
        async_config_entry_first_refresh(). Calling it again here raced
        with that (create_task() gives no ordering guarantee), sending
        two near-simultaneous status() queries to the device. The lock
        forces them to serialize instead of literally overlapping, but
        firing them back-to-back that fast was still enough to confuse
        some devices' local protocol handling — hence "No 'dps' in
        status response" showing up right after the lock was added.
        """
        _LOGGER.info("Starting TinyTuya listener loop for %s", self.device_id)
        self._listener_task = self.hass.loop.create_task(self._listen_loop())
        self._heartbeat_task = self.hass.loop.create_task(self._heartbeat_loop())
        self._fallback_poll_task = self.hass.loop.create_task(self._fallback_poll_loop())

    async def _listen_loop(self):
        """Loop to receive instant data from the device.

        Local moda özgü: bu döngü verinin TEK kaynağı, opsiyonel bir
        optimizasyon değil — local bağlantıda update_interval None (bkz.
        __init__), yani HA'nın periyodik poll mekanizması hiç devreye
        girmiyor. Önceden bu döngü İLK hatada tamamen durup bir daha
        kendiliğinden denemiyordu ("periyodik poll zaten devam ediyor"
        varsayımıyla) — ama local modda öyle bir poll yok, bu yüzden
        geçici bir socket hatası (örn. _local_socket_lock timeout'u,
        bağlantı sıfırlanması) tüm sensörleri kalıcı olarak dondurup
        sadece "reload" ile düzelmesine yol açıyordu (bkz. issue #74).
        Artık hata durumunda döngü ölmüyor, backoff ile yeniden deniyor.
        """
        consecutive_errors = 0
        while True:
            try:
                await asyncio.sleep(0.05)
                data = await self.hass.async_add_executor_job(self._local_receive)
                self._merge_pushed_frame(data)
                consecutive_errors = 0
                await asyncio.sleep(0.1)
            except Exception as err:
                consecutive_errors += 1
                backoff = min(5.0 * consecutive_errors, 30.0)
                # A single failure (e.g. a lock-acquire timeout on a busy
                # device) usually recovers on the next retry: debug only for
                # the first failure in a streak, warning from the second on.
                log = _LOGGER.warning if consecutive_errors > 1 else _LOGGER.debug
                log(
                    "Local instant-update listener hit an error (%s) — "
                    "retrying in %.0fs (consecutive failures: %d)",
                    err, backoff, consecutive_errors,
                )
                await asyncio.sleep(backoff)

    def _merge_pushed_frame(self, data) -> None:
        """Merge a frame read from the shared socket (a receive() push or
        a heartbeat reply that happened to carry a status push) into
        self.data."""
        if not (isinstance(data, dict) and 'dps' in data):
            return
        _LOGGER.debug("Instant update received: %s", data['dps'])
        # A frame from the device proves it is online (a failed fallback
        # poll may have flagged it offline).
        self.is_online = True
        new_data = self._process_local_dps(data['dps'])
        if new_data:
            self._apply_sent_cache(new_data)
            # Bu push muhtemelen sadece DEĞİŞEN DP'leri içeriyor
            # (tam bir status() snapshot'ı değil). self.data'nın
            # üzerine tamamen yazmak (replace) yerine mevcut
            # verinin üstüne merge ediyoruz — yoksa henüz bu
            # push'ta yer almayan tüm diğer sensör/switch/text
            # değerleri anında kaybolurdu.
            merged = {**(self.data or {}), **new_data}
            self.async_set_updated_data(merged)

    async def _heartbeat_loop(self):
        """Loop to keep the connection alive. _listen_loop ile aynı
        gerekçeyle: local modda bağımsız bir periyodik poll yok, bu
        yüzden bu döngü de hata durumunda kalıcı olarak durmak yerine
        yeniden deniyor — aksi halde soket sessizce ölür, _listen_loop
        da onun peşinden sürekli hata almaya başlar."""
        while True:
            try:
                if self.local_device:
                    reply = await self.hass.async_add_executor_job(self._local_heartbeat)
                    # nowait=False reads one frame; if a status push won
                    # the race it arrives here instead of in _listen_loop.
                    self._merge_pushed_frame(reply)
                await asyncio.sleep(5)
            except Exception as err:
                _LOGGER.debug(
                    "Heartbeat loop hit an error (%s) — retrying in 5s.", err,
                )
                await asyncio.sleep(5)

    async def _fallback_poll_loop(self):
        """Periodic safety-net refresh for local mode (see
        _FALLBACK_POLL_INTERVAL). Reuses the normal status() path of
        _async_update_data, so it adds no new device-query logic."""
        while True:
            try:
                await asyncio.sleep(self._FALLBACK_POLL_INTERVAL)
                # Not async_request_refresh(): a single transient failure
                # (lock timeout, empty frame) would mark every entity
                # unavailable until the next push. Keep the last data and
                # try again next cycle instead.
                try:
                    data = await self._async_update_data()
                except UpdateFailed as err:
                    _LOGGER.debug("Fallback poll failed (%s); keeping last data.", err)
                    continue
                if data:
                    # Merge onto current data: a push may have landed
                    # while this poll was awaiting the device.
                    self.async_set_updated_data({**(self.data or {}), **data})
            except asyncio.CancelledError:
                raise
            except Exception as err:
                _LOGGER.debug(
                    "Fallback poll loop hit an error (%s) — will retry next cycle.", err,
                )

    # ============================================================================
    # MQTT (tuya_sharing) — opsiyonel, bkz. sharing_mqtt.py
    # ============================================================================

    async def _async_start_mqtt(self) -> None:
        """CONF_USER_CODE tanımlıysa (kullanıcı kurulumda QR onayı
        yaptıysa) MQTT'yi başlatmayı dener. __init__.py'den, ilk refresh
        (dolayısıyla model_mapping'in dolu olması) garantilendikten
        SONRA çağrılmalı — SharingMQTT.async_start() model_mapping'e
        muhtaç, local moddaki _listen_loop'un aksine bu raceyi tolere
        edemez."""
        if self.connection_type != "cloud" or not self.config_entry.data.get(CONF_USER_CODE):
            return
        if self._shutting_down:
            return

        # Tuya message quota protection (see const.py). Quiet devices keep
        # MQTT; models known to stream every second, and devices that proved
        # chatty earlier, stay on regular polling unless the user allows it.
        if not self.config_entry.options.get(CONF_MQTT_ALLOW_CHATTY, False):
            if (self.model_mapping or {}).get("mqtt_push") is False:
                _LOGGER.info(
                    "MQTT push is not started for model %s: this device streams a "
                    "measurement about every second and would use up the Tuya "
                    "message quota. Regular polling is used instead (you can allow "
                    "MQTT in the connection options).",
                    self.model_id,
                )
                return
            if self.config_entry.data.get(CONF_MQTT_DISABLED_CHATTY):
                _LOGGER.info(
                    "MQTT push stays off for %s: it was switched off earlier because "
                    "the device sends too many messages. Regular polling is used.",
                    self.device_id,
                )
                return

        from .sharing_mqtt import SharingMQTT

        self.sharing_mqtt = SharingMQTT(self.hass, self)
        started = await self.sharing_mqtt.async_start()
        if self._shutting_down:
            await self.sharing_mqtt.async_stop()
            return
        if started and self.sharing_mqtt.sufficient:
            # MQTT ham dinleyicisi (dpId -> model dp_mapping) bu cihazın
            # TÜM DP'lerini görebiliyor -> sık poll'a gerek yok; sadece
            # seyrek bir güvenlik poll'u kalır (bkz. _mqtt_set_active).
            self._mqtt_set_active(True)
        elif started:
            # Model dp_mapping boş: ham push'ları kodlayamıyoruz, o yüzden
            # periyodik poll normal sıklıkta sürer.
            _LOGGER.info(
                "MQTT bağlandı ama model dp_mapping boş — periyodik poll (%s) "
                "normal şekilde devam ediyor.",
                self.update_interval,
            )
        else:
            _LOGGER.info(
                "MQTT başlatılamadı, periyodik poll (%s) ile devam ediliyor.",
                self.update_interval,
            )

    def _mqtt_set_active(self, active: bool) -> None:
        """MQTT bağlantısı sağlıklıyken (active=True) sık periyodik
        poll'u kapatıp yerine SEYREK bir güvenlik poll'u koyar; koparsa
        (active=False) eski haline döndürüp bir kerelik anlık yenileme
        tetikler. sharing_mqtt.py'nin hem ilk bağlantı kurulumunda hem de
        kopma/yeniden bağlanma sağlık kontrolünde çağırdığı tek yer burası.

        Güvenlik poll'u update_interval'e DEĞİL ayrı bir zamanlayıcıya
        bağlı: async_set_updated_data() (her MQTT push'unda çağrılıyor)
        HA'nın planlı sonraki poll'unu her seferinde sıfırlıyor; ölçümler
        saniyede bir geldiğinden update_interval tabanlı bir poll hiç
        tetiklenmezdi. Başlangıç değerleri (ayar DP'leri) MQTT'den
        gelmediği için ilk refresh zaten restart'ta yapılıyor."""
        self._mqtt_cancel_safety_poll()

        if active:
            if self._pre_mqtt_update_interval is None:
                self._pre_mqtt_update_interval = self.update_interval
            # Kullanıcı daha seyrek bir aralık seçtiyse onu aşağı çekme.
            safety = timedelta(minutes=MQTT_SAFETY_POLL_MINUTES)
            if self._pre_mqtt_update_interval and self._pre_mqtt_update_interval > safety:
                safety = self._pre_mqtt_update_interval
            self.update_interval = None

            async def _safety_poll(_now) -> None:
                await self.async_request_refresh()

            self._mqtt_safety_unsub = async_track_time_interval(
                self.hass, _safety_poll, safety
            )
            _LOGGER.info(
                "MQTT aktif — sık periyodik poll kapatıldı, güvenlik poll'u %s.", safety
            )
        else:
            if self._pre_mqtt_update_interval is not None:
                self.update_interval = self._pre_mqtt_update_interval
            _LOGGER.info("MQTT pasif — periyodik poll (%s) devam ediyor.", self.update_interval)
            self.hass.async_create_task(self.async_request_refresh())

    def _mqtt_cancel_safety_poll(self) -> None:
        unsub = getattr(self, "_mqtt_safety_unsub", None)
        if unsub is not None:
            unsub()
            self._mqtt_safety_unsub = None

    # ------------------------------------------------------------------
    # Online takibi (cloud / MQTT) — bkz. online_tracker.py
    # ------------------------------------------------------------------

    def _refresh_online_state(self) -> None:
        """Tracker'ın kararını is_online'a yansıtır; değiştiyse sensörleri
        hemen günceller. Local modda is_online kendi yolundan yönetilir."""
        if self.connection_type != "cloud":
            return
        now = time.time()
        online = self.online.is_online(now)
        if online is None or online == self.is_online:
            return
        self.is_online = online
        self._previous_online = online
        _LOGGER.info(
            "Online status değişti: %s (silence %s min, timeout %s min)",
            "ONLINE" if online else "OFFLINE",
            int((self.online.silence_s(now) or 0) // 60),
            int(self.online.timeout_s() // 60),
        )
        self.async_update_listeners()

    def _start_online_timer(self) -> None:
        """Dakikada bir online durumunu yeniden değerlendirir: MQTT modunda
        poll çok seyrek, süre dolsa bile durum bu olmadan değişmezdi."""
        if self._online_timer_unsub is not None or self.connection_type != "cloud":
            return
        on_unload = getattr(self.config_entry, "async_on_unload", None)
        if on_unload is None:
            # config_flow doğrulaması gerçek bir entry yerine vekil nesne veriyor
            return
        self._online_timer_unsub = async_track_time_interval(
            self.hass, self._online_tick, timedelta(seconds=60)
        )
        on_unload(self._cancel_online_timer)

    def _cancel_online_timer(self) -> None:
        if self._online_timer_unsub is not None:
            self._online_timer_unsub()
            self._online_timer_unsub = None

    async def _online_tick(self, _now) -> None:
        self._refresh_online_state()
        sm = self.sharing_mqtt
        if sm is not None and sm.connected and self.online.should_verify(time.time()):
            # Konuşkan bir cihaz beklenmedik şekilde sustu: MQTT akışı mı
            # bozuk, cihaz mı gitti? Tek bir bulut sorgusu bunu netleştirir
            # (bulutta yeni DP zamanı varsa cihaz yaşıyor demektir).
            self.online.mark_verified(time.time())
            _LOGGER.info("Chatty device went silent — running one verification poll.")
            await self.async_request_refresh()

    def _mqtt_note_message(self, last_ts, count) -> None:
        """sharing_mqtt.py'den (event loop thread'inde): bu cihazdan bir MQTT
        mesajı geldi. last_ts: cihazın raporlama zamanı (ms) ya da None."""
        self.online.note_message(last_ts, time.time(), count)
        self._refresh_online_state()
        if (
            self.online.stream_chatty
            and not self._chatty_dropped
            and self.sharing_mqtt is not None
            and not self.config_entry.options.get(CONF_MQTT_ALLOW_CHATTY, False)
        ):
            self._chatty_dropped = True
            self.hass.async_create_task(self._mqtt_drop_chatty())

    async def _mqtt_drop_chatty(self) -> None:
        """The device streams far too many messages: leave MQTT for it, go
        back to regular polling and remember the decision, so a restart does
        not subscribe again. Every message counts against the user's Tuya
        message quota, so staying subscribed is not an option."""
        _LOGGER.warning(
            "Device %s sends a message about every second. Leaving MQTT for it to "
            "protect the Tuya message quota; regular polling is used instead. "
            "(Connection options: allow MQTT for chatty devices to override.)",
            self.device_id,
        )
        sm = self.sharing_mqtt
        if sm is not None:
            await sm.async_stop()
        self._mqtt_set_active(False)
        self._persist_entry_data(**{CONF_MQTT_DISABLED_CHATTY: True})

    def _mqtt_apply_push(self, new_data: dict) -> None:
        """sharing_mqtt.py'den (zaten event loop thread'ine güvenli
        şekilde geçmiş olarak, call_soon_threadsafe ile) çağrılır — gelen
        her DP, "yeterli/yetersiz" ayrımına BAKILMAKSIZIN koşulsuz
        uygulanır (bkz. sharing_mqtt.py._on_raw_message). "Yeterlilik"
        sadece periyodik poll'u duraklatıp duraklatmama kararında
        kullanılıyor — MQTT'nin gördüğü her DP, kapsama ne olursa olsun
        doğru ve güvenilir bir anlık güncelleme."""
        current = self.data or {}
        def _same(code: str, new) -> bool:
            old = current.get(code)
            if isinstance(old, dict) and isinstance(new, dict):
                return old.get("value", object()) == new.get("value", object())
            return old == new

        if current and all(_same(code, value) for code, value in new_data.items()):
            # Nothing changed (devices repeat unchanged values): skip the
            # whole entity update.
            return
        merged = {**current, **new_data}
        self.async_set_updated_data(merged)

    async def _mqtt_trigger_refresh(self) -> None:
        """sharing_mqtt.py'den çağrılır — bu cihaz için MQTT'nin gördüğü
        DP kümesi YETERSİZ (bkz. SharingMQTT.sufficient), o yüzden her
        push'ta (_mqtt_apply_push'a EK olarak, onun yerine değil) "bir
        şey değişti" sinyali olarak da alıp tam bir API sorgusu
        tetikliyoruz — push'un hiç tanımadığımız/görmediğimiz DP'leri de
        bu şekilde eninde sonunda periyodik pollün kapsamına giriyor.

        Debounce: kullanıcının kendi ayarladığı poll süresinden
        (self.update_interval) daha sık tetiklenmez. Standart-dışı
        DP'lerini sık güncelleyen cihazlarda her ham push'un ayrı bir
        Cloud API çağrısına dönüşmesi, kullanıcının aylık API kotasını
        hızla eritebiliyordu — bu, push'un İÇERİĞİNİ uygulamayı
        (_mqtt_apply_push, her zaman koşulsuz çalışır) etkilemiyor,
        sadece bu EKSTRA tam-sorguyu kullanıcının zaten beklediği
        sıklıkla sınırlıyor."""
        interval = self.update_interval.total_seconds() if self.update_interval else 60.0
        now = time.monotonic()
        if now - self._last_mqtt_trigger_refresh < interval:
            return
        self._last_mqtt_trigger_refresh = now
        await self.async_request_refresh()

    def _optimistic_update(self, code: str, value: Any) -> None:
        """Kabul edilmiş bir komutu cihaz yankısı beklemeden self.data'ya
        yansıt.

        Kod self.data'da HENÜZ yoksa da EKLER: Tuya'nın cloud shadow'u
        sadece cihazın (yeniden) raporladığı DP'leri taşır — nadiren
        değişen bir ayar shadow'dan tamamen düşebiliyor (Rotenso Windmi
        dp 110 night_mode'da olduğu gibi: değer 2026-06-20'den beri hiç
        raporlanmayınca önce Tuya app panelinden, sonra entity'den kayboldu).
        Yazma başarılı olduğunda cihaz DP'yi yeniden raporlar; o ana kadar
        değerin burada tutulması entity'yi kullanılabilir tutar."""
        if self.data is None:
            return
        entry = dict(self.data.get(code) or {})
        entry['value'] = value
        entry['timestamp'] = int(time.time() * 1000)
        if 'dp_id' not in entry:
            dp_id = self.get_dp_id(code)
            if dp_id is not None:
                entry['dp_id'] = dp_id
        self.data[code] = entry
        self.async_update_listeners()

    def _carry_forward_missing(self, new_data: dict) -> None:
        """Keep last-known values of entity DPs the new cloud poll lacks.

        The cloud shadow drops DPs the device has not re-reported lately
        (Rotenso Windmi dp 110 night_mode reports only right after it is
        written). Replacing coordinator.data wholesale made such a value
        vanish on the very next poll, so the entity flipped back to
        unknown/unavailable. Mapped codes we already know a value for are
        kept until the device reports a new one. Local polls already merge
        (see _process_local_dps)."""
        for code, entry in (self.data or {}).items():
            if code not in new_data and code in self.dp_mapping.values():
                new_data[code] = entry

    def _apply_sent_cache(self, new_data: dict):
        """Gelen veride eski değer varsa, son gönderilen değeri zorla uygula."""
        current_time = time.time()
        for code, (sent_value, sent_time) in list(self._sent_value_cache.items()):
            if current_time - sent_time > self._cache_timeout:
                del self._sent_value_cache[code]
                # The window is over: this report is the device's own word.
                # Only now is a different value a real refusal. Inside the
                # window it is just the echo of the state before the write
                # (or of an older write), which the device sends routinely.
                if code in new_data and new_data[code]['value'] != sent_value:
                    _LOGGER.warning(
                        "Device did not take %s = %s: it still reports %s %.0f s after the write",
                        code, sent_value, new_data[code]['value'], current_time - sent_time,
                    )
                continue

            if code in new_data and new_data[code]['value'] != sent_value:
                _LOGGER.debug("Device echoed the old value (%s = %s), showing the sent %s until it reports",
                              code, new_data[code]['value'], sent_value)
                new_data[code]['value'] = sent_value
                new_data[code]['timestamp'] = int(time.time() * 1000)

    def _process_local_dps(self, dps: dict) -> dict:
        """Helper to convert raw DPS to our data format."""
        data = {}
        current_ms = int(time.time() * 1000)
        current_str = datetime.fromtimestamp(current_ms / 1000).strftime('%Y-%m-%d %H:%M:%S')
      
        for dp_str, value in dps.items():
            try:
                dp_id = int(dp_str)
                code = self.dp_mapping.get(dp_id)
                if not code and self.discovery_enabled:
                    # Unknown to both the model file and the cloud schema
                    # (or no schema at all): keep it under a synthetic
                    # code so discovery can still expose it.
                    code = f"dp_{dp_id}"
                if code:
                    data[code] = {
                        'value': value,
                        'timestamp': current_ms,
                        'type': str(type(value).__name__),
                        'last_update': current_str,
                        'dp_id': dp_id,
                    }
            except ValueError:
                continue
      
        if self.data and isinstance(self.data, dict):
            updated_data = dict(self.data)
            updated_data.update(data)
            return updated_data
          
        return data

    # ============================================================================
    # API / İMZA
    # ============================================================================

    def _calculate_sign(self, t: str, path: str, access_token: str = None, method: str = "GET", body: str = "") -> str:
        """Calculate signature for API requests."""
        str_to_sign = []
        str_to_sign.append(method)
        str_to_sign.append(hashlib.sha256(body.encode('utf8') if body else ''.encode('utf8')).hexdigest())
        str_to_sign.append("")
        str_to_sign.append(path)
        str_to_sign = '\n'.join(str_to_sign)
      
        message = self.access_id
        if access_token:
            message += access_token
        message += t + str_to_sign
      
        signature = hmac.new(
            self.access_key.encode('utf-8'),
            message.encode('utf-8'),
            hashlib.sha256
        ).hexdigest().upper()
      
        return signature

    def _has_cloud_credentials(self) -> bool:
        return bool(self.access_id and self.access_key and self.api_endpoint)

    async def _get_token(self) -> bool:
        """Get access token from Tuya API - hem cloud hem local için kullanılır."""
        import time as _time
        if self.access_token and _time.time() < self._token_expires_at:
            _LOGGER.debug("Token hâlâ geçerli (%.0f sn kaldı), yeniden alınmıyor",
                          self._token_expires_at - _time.time())
            return True

        # A device set up as "Local (manual)" has no cloud credentials at all;
        # without this check the signing code fails with a cryptic
        # "NoneType + str" error.
        if not self._has_cloud_credentials():
            raise UpdateFailed(
                "No cloud credentials (Access ID / Access Key / region) are "
                "saved for this device, so the Tuya cloud cannot be used"
            )

        try:
            t = str(int(time.time() * 1000))
            sign = self._calculate_sign(t, TOKEN_PATH)
          
            headers = {
                'client_id': self.access_id,
                'sign': sign,
                't': t,
                'sign_method': 'HMAC-SHA256'
            }
          
            url = f"{self.api_endpoint}{TOKEN_PATH}"
          
            response = await self.hass.async_add_executor_job(
                make_api_request,
                url,
                headers
            )
          
            if response.status_code != 200:
                _LOGGER.error("Token endpoint HTTP %s döndü", response.status_code)
                raise ConfigEntryAuthFailed(ERROR_AUTH)
          
            result = response.json()
            if not result.get('success', False):
                error_msg = result.get('msg', 'Bilinmeyen hata')
                _LOGGER.error("Token alınamadı: %s", error_msg)
                raise ConfigEntryAuthFailed(f"{ERROR_AUTH}: {error_msg}")
          
            self.access_token = result['result']['access_token']
            # Tuya "expire_time" alanını saniye cinsinden döndürüyor
            # (tipik 7200sn = 2 saat). Alan yoksa güvenli tarafta kalıp
            # 2 saat varsayıyoruz. 5 dakikalık güvenlik payıyla erken
            # yeniliyoruz ki tam sınırda bir yarış durumu yaşanmasın.
            expire_seconds = result['result'].get('expire_time', 7200)
            self._token_expires_at = time.time() + max(expire_seconds - 300, 60)
            _LOGGER.info(
                "Access token başarıyla alındı (yaklaşık %.0f dakika sonra yenilenecek)",
                (self._token_expires_at - time.time()) / 60,
            )

            # Bir sonraki setup retry'ı (veya HA restart'ı) bu token'ı
            # network'e gitmeden reuse edebilsin diye entry.data'ya
            # yazıyoruz (bkz. issue #77, __init__'teki cache okuma).
            # Cache-only keys: the update listener does not reload for
            # them (config_fingerprint.py).
            self._persist_entry_data(**{
                CONF_CACHED_ACCESS_TOKEN: self.access_token,
                CONF_CACHED_TOKEN_EXPIRES_AT: self._token_expires_at,
            })

            return True
          
        except ConfigEntryAuthFailed:
            raise
        except Exception as err:
            _LOGGER.error("Token alma hatası: %s", str(err))
            raise UpdateFailed(f"{ERROR_CONN}: {str(err)}")

    # ============================================================================
    # CİHAZ BİLGİSİ
    # ============================================================================

    def _known_device_name(self) -> str | None:
        """The device name we already know without asking the cloud: the copy
        saved in the entry, else the name Home Assistant's device registry has
        from earlier cloud runs. Entity unique_ids are built from the name, so
        falling back to a generic one would create duplicate entities."""
        name = self.config_entry.data.get(CONF_CACHED_DEVICE_NAME)
        if name:
            return name
        try:
            from homeassistant.helpers import device_registry as dr

            device = dr.async_get(self.hass).async_get_device_by_identifier(
                (DOMAIN, self.device_id), self.config_entry.entry_id
            )
            if device is not None and device.name:
                return device.name
        except Exception:  # noqa: BLE001
            pass
        return None

    def _apply_known_device_name(self) -> None:
        name = self._known_device_name()
        if not name:
            return
        self.device_name = name
        self.device_info = DeviceInfo(
            identifiers={(DOMAIN, self.device_id)},
            name=name,
            manufacturer=DEFAULT_MANUFACTURER,
            model=DEFAULT_MODEL,
        )
        _LOGGER.info("Cloud did not answer; keeping the known device name: %s", name)

    async def get_device_info(self) -> dict:
        """Get device information."""
        if self.connection_type == "cloud":
            try:
                # _get_token() artık expiry'yi kendi içinde kontrol ediyor,
                # bu yüzden koşulsuz çağırmak güvenli (token hâlâ geçerliyse
                # network isteği bile atmıyor).
                await self._get_token()
                  
                t = str(int(time.time() * 1000))
                path = f"/v1.0/devices/{self.device_id}"
                sign = self._calculate_sign(t, path, self.access_token)
              
                headers = {
                    'client_id': self.access_id,
                    'access_token': self.access_token,
                    'sign': sign,
                    't': t,
                    'sign_method': 'HMAC-SHA256',
                }
              
                url = f"{self.api_endpoint}{path}"
                _LOGGER.info("Getting device info from API...")
              
                response = await self.hass.async_add_executor_job(
                    make_api_request,
                    url,
                    headers
                )
              
                result = response.json()
              
                if result.get('success', False):
                    device_data = result['result']
                    self.device_name = device_data.get('name', DEFAULT_NAME)
                    product_name = device_data.get('product_name', DEFAULT_MODEL)
                    # Entity unique_ids are derived from this name, so keep a
                    # copy for local mode (no cloud there).
                    if (
                        device_data.get('name')
                        and self.config_entry.data.get(CONF_CACHED_DEVICE_NAME) != self.device_name
                    ):
                        self._persist_entry_data(**{CONF_CACHED_DEVICE_NAME: self.device_name})
                  
                    _LOGGER.info("Device name set to: %s", self.device_name)
                  
                    self.device_info = DeviceInfo(
                        identifiers={(DOMAIN, self.device_id)},
                        name=self.device_name,
                        manufacturer=DEFAULT_MANUFACTURER,
                        model=product_name,
                    )
                    return device_data
                else:
                    _LOGGER.warning("Failed to get device info, using default name: %s", DEFAULT_NAME)
                    self._apply_known_device_name()
                    return {}
                  
            except Exception as err:
                _LOGGER.error("Error getting device info: %s", str(err))
                self._apply_known_device_name()
                return {}
        else:
            # Keep the exact cloud name when we know it: entity unique_ids
            # are built from it, so a different name would create duplicates.
            self.device_name = (
                self._known_device_name()
                or f"Tuya Heat Pump (Local) {self.device_id[-6:]}"
            )
            self.device_info = DeviceInfo(
                identifiers={(DOMAIN, self.device_id)},
                name=self.device_name,
                manufacturer=DEFAULT_MANUFACTURER,
                model="Local Device",
            )
            return {}

    async def get_device_model(self) -> dict:
        """Get device model information - local modda da cloud API kullanılır."""
        _LOGGER.info("get_device_model çağrıldı - connection_type: %s", self.connection_type)

        # ── CACHE KONTROLÜ ──────────────────────────────────────────────────────
        # config_entry.data içinde daha önce kaydedilmiş model_id var mı?
        # Anahtar olarak device_id kullanılıyor → aynı modelden 2 cihaz olsa bile
        # her biri kendi config_entry'sine yazar, birbirini etkilemez.
        cached_model_id = self.config_entry.data.get(CONF_CACHED_MODEL_ID)
        cached_for_device = self.config_entry.data.get(CONF_CACHED_MODEL_DEVICE_ID)
        cached_schema = self.config_entry.data.get(CONF_CACHED_MODEL_SCHEMA)

        # The schema is only needed for register discovery. Entries that
        # were cached before the schema cache existed (cached_schema is
        # None) fall through to the cloud call once so the schema gets
        # cached too; after that, restarts stay fully offline again.
        schema_needed = self.discovery_enabled and cached_schema is None

        if cached_model_id and cached_for_device == self.device_id and not schema_needed:
            _LOGGER.info(
                "✅ model_id config_entry cache'den alındı: %s → buluta bağlanılmıyor",
                cached_model_id
            )
            self.model_id = cached_model_id
            self._set_device_schema(schema_from_cache(cached_schema))
            self.model_mapping = await async_load_model_mapping(self.hass, self.model_id)
            self._build_dp_mapping()
            return {}
        # ────────────────────────────────────────────────────────────────────────

        if not self._has_cloud_credentials():
            _LOGGER.warning(
                "No saved model and no cloud credentials for %s: using the "
                "default model mapping. Re-add the device with "
                "Local (manual) and pick its model to get the right entities.",
                self.device_id,
            )
            self.model_id = "default"
            self.model_mapping = load_model_mapping("default")
            self._build_dp_mapping()
            return {}

        try:
            # _get_token() artık expiry'yi kendi içinde kontrol ediyor,
            # bu yüzden koşulsuz çağırmak güvenli.
            await self._get_token()
            
            t = str(int(time.time() * 1000))
            path = f"/v2.0/cloud/thing/{self.device_id}/model"
            sign = self._calculate_sign(t, path, self.access_token)
          
            headers = {
                'client_id': self.access_id,
                'access_token': self.access_token,
                'sign': sign,
                't': t,
                'sign_method': 'HMAC-SHA256',
            }
          
            url = f"{self.api_endpoint}{path}"
            _LOGGER.info("Cloud API'den model bilgisi alınıyor: %s", url)
          
            response = await self.hass.async_add_executor_job(
                make_api_request,
                url,
                headers
            )
          
            result = response.json()
          
            if result.get('success', False):
                model_str = result['result'].get('model', '{}')
                model_info = json.loads(model_str) if model_str else {}
                self.model_id = model_info.get('modelId')
                _LOGGER.info("✅ Model ID alındı: %s", self.model_id)

                # Full register map of the device (every DP with type,
                # access mode, ranges, labels) — the basis for discovery.
                self._set_device_schema(parse_device_schema(model_info))

                self.model_mapping = await async_load_model_mapping(self.hass, self.model_id)
                self._build_dp_mapping()

                # ── CACHE'E YAZ ─────────────────────────────────────────────────
                # Bir sonraki HA başlatmasında buluta gerek kalmaz.
                # "default" fallback durumunda kaydetmiyoruz — gerçek model ID
                # geldiğinde tekrar denesin diye.
                if self.model_id and self.model_id != "default":
                    self._persist_entry_data(
                        **{CONF_CACHED_MODEL_ID: self.model_id,
                           CONF_CACHED_MODEL_DEVICE_ID: self.device_id},
                        **{CONF_CACHED_MODEL_SCHEMA: compact_schema(self.device_schema)},
                    )
                    _LOGGER.info("✅ model_id config_entry'e kaydedildi: %s", self.model_id)
                # ────────────────────────────────────────────────────────────────

                return model_info
            else:
                _LOGGER.warning("Model API success=false → default kullanılıyor. Msg: %s", result.get('msg', '—'))
                self.model_id = "default"
              
        except Exception as err:
            _LOGGER.warning("Model bilgisi alınamadı: %s → default mapping kullanılacak", str(err))
            self.model_id = "default"

        # Default fallback. If we only got here because the schema cache
        # was missing but a model id WAS cached, keep using that model
        # file rather than silently degrading to "default".
        if cached_model_id and cached_for_device == self.device_id:
            self.model_id = cached_model_id
            self._set_device_schema(schema_from_cache(cached_schema))
            self.model_mapping = await async_load_model_mapping(self.hass, self.model_id)
            self._build_dp_mapping()
            _LOGGER.info("Cached model %s kept (schema fetch will be retried next start)", self.model_id)
            return {}
        self.model_mapping = await async_load_model_mapping(self.hass, "default")
        self._build_dp_mapping()
        _LOGGER.info("Default model mapping yüklendi - %d DP tanımlı", len(self.dp_mapping))
        return {}

    # ============================================================================
    # KOMUT GÖNDERME
    # ============================================================================

    def _find_conversion_expr(self, code: str, field: str = 'conversion') -> str | None:
        """This code's `conversion` (read side) or `api_conversion` (write
        side) expression from the model mapping, or None (raw-field
        entries, unknown codes, no such expression)."""
        if not self.model_mapping:
            return None
        for entity_type in ('sensors', 'binary_sensors', 'switches', 'numbers', 'selects', 'texts'):
            for key, cfg in (self.model_mapping.get(entity_type) or {}).items():
                if 'field_index' in cfg:
                    continue
                if cfg.get('code', key) != code:
                    continue
                # A read-only sensor may share the code of the writable
                # number; for api_conversion, look past entries without it.
                if field in cfg:
                    return cfg[field]
        return None

    _DOWNSCALE_RE = re.compile(r"^\s*value\s*/\s*[\d.]+\s*$")

    def _is_write_downscale(self, code: str) -> bool:
        """True when this DP's api_conversion is a plain division
        ("value / 10"). Decided from the model file, not from the size of
        the result, so a unit conversion like °C→°F is never mistaken for
        one."""
        expr = self._find_conversion_expr(code, 'api_conversion')
        return bool(expr and self._DOWNSCALE_RE.match(expr))

    def _resolve_cache_value(self, code: str, value: Any, display_value: Any) -> Any:
        """What to cache (and show optimistically) after a write so the
        next read, which re-applies this DP's read-side `conversion`,
        reproduces the right value.

        Most DPs have no read scale: display_value is right. DPs scaled on
        both read and write (conversion "value / 10" + api_conversion
        "int(value * 10)") need the wire value instead, or the read
        conversion applies twice (26 -> 2.6). Decided by checking whether
        the read conversion maps `value` back to `display_value`."""
        if value == display_value:
            return display_value
        conversion_expr = self._find_conversion_expr(code)
        if conversion_expr is not None:
            try:
                if Conversion(conversion_expr).convert(value) == display_value:
                    return value
            except Exception:
                pass
        return display_value

    async def send_command(
        self, code: str, value: Any, _retry: bool = True, display_value: Any = None,
    ) -> bool:
        """Send command to device - local için debounce ile en son değeri gönder.

        _retry: dahili kullanım için. Cloud modda "token invalid" hatası
        alınırsa (kök neden artık _get_token()'daki expiry takibiyle
        düzeltildi, ama sunucu tarafında erken/manuel bir invalidation
        ihtimaline karşı savunma amaçlı), access_token'ı temizleyip TEK
        seferliğine tekrar dener — poll'daki (_async_update_data) aynı
        self-healing davranışın komut gönderme tarafındaki karşılığı.

        display_value: the entity's own native value before api_conversion
        (defaults to `value`). `value` is what goes on the wire. They
        differ on DPs scaled asymmetrically (e.g. written as value / 10,
        read unscaled); the optimistic update and _sent_value_cache must
        hold whatever the next read will reproduce (see
        _resolve_cache_value), or the entity briefly shows the wire value
        and _apply_sent_cache rejects the correct echo as stale.
        """
        if self._closing:
            _LOGGER.warning("Write %s = %s refused: connection is shutting down", code, value)
            return False
        if display_value is None:
            display_value = value
        # HA'nın NumberEntity.async_set_native_value'su HER ZAMAN float
        # gönderir (örn. 39.0), ama Tuya'da "float" diye bir DP tipi yok —
        # sayısal DP'lerin hepsi Integer (gerekirse scale ile). Tam sayı
        # değerindeki bir float'ı (örn. 39.0) JSON'da öyle bırakıp cloud'a
        # göndermek Tuya cloud'unda "success: true" dönebiliyor ama cihaz
        # tip uyuşmazlığından yazmayı sessizce yok sayabiliyor (bkz. issue
        # #80 — temp_set1 yazımı 8sn sonra eski değere dönüyordu). Burada
        # tek noktadan normalize ediyoruz ki her code/model için ayrı ayrı
        # "int(value)" yazmaya gerek kalmasın.
        #
        # Exception: a write-side DOWN-scale (e.g. api_conversion
        # "value / 10", upstream issue #53) — there a whole wire value
        # like 4.0 (from 40) is kept as-is, because some devices read the
        # bare integer differently. Up-scaled ("value * 10") and unscaled
        # writes are still normalized to int (issue #80).
        if (
            isinstance(value, float)
            and value.is_integer()
            and not (value != display_value and self._is_write_downscale(code))
        ):
            value = int(value)
        try:
            if self.connection_type == "cloud":
                # _get_token() artık expiry'yi kendi içinde kontrol ediyor,
                # bu yüzden koşulsuz çağırmak güvenli (token hâlâ geçerliyse
                # network isteği bile atmıyor).
                await self._get_token()
                t = str(int(time.time() * 1000))
                path = DEVICE_COMMAND_PATH.format(device_id=self.device_id)
              
                properties = {code: value}
                properties_json = json.dumps(properties)
                body_dict = {"properties": properties_json}
              
                body_str = json.dumps(body_dict)
                sign = self._calculate_sign(t, path, self.access_token, "POST", body_str)
              
                headers = {
                    'client_id': self.access_id,
                    'access_token': self.access_token,
                    'sign': sign,
                    't': t,
                    'sign_method': 'HMAC-SHA256',
                    'Content-Type': 'application/json'
                }
              
                url = f"{self.api_endpoint}{path}"
                _LOGGER.info("Cloud komut (v2.0) - ham değer: %s = %s", code, value)
              
                response = await self.hass.async_add_executor_job(
                    make_api_request,
                    url,
                    headers,
                    "POST",
                    body_dict
                )
              
                result = response.json()
              
                if result.get('success', False):
                    _LOGGER.info("✅ Cloud komut başarılı: %s = %s", code, value)
                    # Local moddaki AYNI mekanizma: son gönderilen değeri
                    # cache'e yazıyoruz ki _apply_sent_cache (aşağıdaki
                    # poll'da çağrılıyor) Tuya cloud'un henüz yetişmediği
                    # bir "eski değer" döndürmesi durumunda bunu düzeltebilsin.
                    cache_value = self._resolve_cache_value(code, value, display_value)
                    self._sent_value_cache[code] = (cache_value, time.time())
                    # Optimistic update: local moddaki ile aynı sebep —
                    # cihazdan/Tuya cloud'undan gerçek yankıyı beklemeden
                    # entity'ye YENİ değeri hemen yansıtıyoruz. Bu olmadan
                    # HA'nın arayüzü kendi tahmini olarak "açık" gösterirken
                    # bizim self.data hâlâ eskiyi taşıyor — aşağıdaki 2sn
                    # sonraki poll, Tuya'nın cloud'u henüz yetişmediyse
                    # hâlâ eski değeri döndürebilir, bu da UI'da "kapandı,
                    # sonra tekrar açıldı" gibi görünen bir titreşime ve
                    # Activity geçmişinde yanlış/eksik bir olay sırasına
                    # yol açıyordu.
                    self._optimistic_update(code, cache_value)
                    await asyncio.sleep(2)
                    await self.async_request_refresh()
                    return True
                else:
                    error_msg = result.get('msg', 'Bilinmeyen hata')
                    if _retry and 'token' in error_msg.lower():
                        _LOGGER.warning(
                            "Cloud komut token hatasıyla başarısız oldu (%s) — "
                            "token temizlenip bir kez daha deneniyor: %s = %s",
                            error_msg, code, value,
                        )
                        self.access_token = None
                        self._token_expires_at = 0.0
                        return await self.send_command(
                            code, value, _retry=False, display_value=display_value,
                        )
                    _LOGGER.error("❌ Cloud komut başarısız: %s = %s → %s", code, value, error_msg)
                    return False
                  
            else:  # Local mod - DEBOUNCE
                if not self.local_device:
                    _LOGGER.error("Local device not initialized")
                    return False
               
                dp_id = next((k for k, v in self.dp_mapping.items() if v == code), None)
                if dp_id is None:
                    _LOGGER.error("No dp_id mapping found for code: %s", code)
                    return False
               
                # Mevcut bekleyen task varsa iptal et
                # (a write already being sent is left to finish: cancelling
                # it cannot stop its executor thread)
                if code in self._pending_commands:
                    task = self._pending_commands[code][1]
                    if self._sending_codes.get(code) is not task:
                        task.cancel()
                        _LOGGER.debug("Önceki debounce iptal edildi: %s", code)
               
                # Son gönderilen değeri cache'e yaz
                cache_value = self._resolve_cache_value(code, value, display_value)
                self._sent_value_cache[code] = (cache_value, time.time())

                # Optimistic update: cihazdan echo/status beklemeden
                # entity'lere YENİ değeri hemen göster. Bunu yapmazsak
                # entity, debounce süresi + cihazın gerçek cevap verme
                # süresi boyunca hâlâ ESKİ değeri gösterir — arada başka
                # bir coordinator güncellemesi UI'ı yeniden çizdirirse
                # kullanıcı "eski değere döndü, sonra düzeldi" gibi bir
                # titreşim görür. self.data burada hemen güncellenince bu
                # titreşim tamamen ortadan kalkıyor; _apply_sent_cache zaten
                # cihazdan gerçekten farklı bir echo gelirse bunu koruyor.
                self._optimistic_update(code, cache_value)

                # Yeni debounce task oluştur
                async def delayed_send():
                    await asyncio.sleep(self._debounce_delay)
                    # Keep writes to one code in order: an older write may
                    # still be inside set_value (threading.Lock does not
                    # wake waiters in arrival order).
                    await self._async_wait_previous_send(code)
                    self._sending_codes[code] = asyncio.current_task()
                    # Waiting may have outlived the sent-value cache window;
                    # restart it so the older write's echo does not
                    # overwrite this value on screen.
                    self._sent_value_cache[code] = (cache_value, time.time())
                    try:
                        result = await self.hass.async_add_executor_job(
                            self._local_set_value, dp_id, value
                        )
                        if isinstance(result, dict) and "Error" in result:
                            # tinytuya reports socket/protocol failures as an
                            # error dict, not an exception
                            _LOGGER.warning("❌ Debounce sonrası başarısız: dp %s (%s) = %s: %s",
                                            dp_id, code, value, result.get("Error"))
                        elif result:
                            _LOGGER.info("✅ Debounce sonrası başarılı: dp %s (%s) = %s", dp_id, code, value)
                        else:
                            # tinytuya returns None when the reply did not reach
                            # set_value: on the persistent socket the listener
                            # often reads the device's status frame first. The
                            # write itself was sent; _apply_sent_cache warns if
                            # the device still reports another value once the
                            # sent-value window is over.
                            _LOGGER.debug("Write sent without a reply to set_value: dp %s (%s) = %s; "
                                          "the device's next report confirms it", dp_id, code, value)
                    except Exception as err:
                        _LOGGER.error("Debounce gönderme hatası %s = %s: %s", code, value, err)
                    finally:
                        # Only clear our own entry: a newer write for the
                        # same code may already have replaced it.
                        me = asyncio.current_task()
                        if self._sending_codes.get(code) is me:
                            del self._sending_codes[code]
                        entry = self._pending_commands.get(code)
                        if entry is not None and entry[1] is me:
                            del self._pending_commands[code]
               
                task = self.hass.loop.create_task(delayed_send())
                self._pending_commands[code] = (value, task)
               
                _LOGGER.info("Local komut debounce beklemede: dp %s (%s) = %s (%.1f sn sonra gönderilecek)",
                             dp_id, code, value, self._debounce_delay)
               
                return True
                  
        except Exception as err:
            _LOGGER.error("Error sending command %s: %s", code, str(err))
            return False

    async def send_raw_field_command(self, raw_source: str, field_index: int,
                                       encoding: str, value) -> bool:
        """Write a single field inside a raw-type DP.

        Tuya raw DPs are opaque byte blobs with no partial write — every
        field write has to re-send the WHOLE payload. This does a
        read-modify-write: takes the most recently polled payload for
        `raw_source` from self.data, patches just this one field's bytes,
        and sends the full patched payload back through the existing
        send_command() path (so cloud/local dispatch, debounce, and the
        sent-value cache all keep working exactly as before).

        Returns False (does not raise) if the payload hasn't been read
        yet — the caller should surface that as "try again after the
        next poll" rather than a hard failure.
        """
        if not self.data or raw_source not in self.data:
            _LOGGER.error(
                "Cannot write raw field '%s': no cached payload yet — "
                "wait for the next poll and try again", raw_source
            )
            return False

        current_b64 = self.data[raw_source].get('value')
        new_b64 = encode_raw_field(current_b64, field_index, encoding, value)
        if new_b64 is None:
            _LOGGER.error(
                "Cannot write raw field '%s' (field_index=%s, encoding=%s): encode failed",
                raw_source, field_index, encoding,
            )
            return False

        async with self._raw_write_lock:
            return await self.send_command(raw_source, new_b64)

    # ============================================================================
    # VERİ GÜNCELLEME (POLL)
    # ============================================================================

    async def _async_update_data(self):
        """Fetch data from Tuya API or local device (Manual Poll)."""
        if self.connection_type == "cloud":
            try:
                # _get_token() artık expiry'yi kendi içinde kontrol ediyor,
                # bu yüzden koşulsuz çağırmak güvenli (token hâlâ geçerliyse
                # network isteği bile atmıyor).
                await self._get_token()
                t = str(int(time.time() * 1000))
                path = DEVICE_DATA_PATH.format(device_id=self.device_id)
                sign = self._calculate_sign(t, path, self.access_token)
               
                headers = {
                    'client_id': self.access_id,
                    'access_token': self.access_token,
                    'sign': sign,
                    't': t,
                    'sign_method': 'HMAC-SHA256',
                }
               
                url = f"{self.api_endpoint}{path}"
               
                response = await self.hass.async_add_executor_job(
                    make_api_request,
                    url,
                    headers
                )
               
                if response.status_code == 401:
                    _LOGGER.warning("401 Unauthorized - token yenileniyor")
                    self.access_token = None
                    self._token_expires_at = 0.0
                    return await self._async_update_data()
               
                if response.status_code != 200:
                    self.cloud_reachable = False
                    _LOGGER.info("Cloud API unreachable (HTTP %s) — device online status unchanged", response.status_code)
                    self.async_update_listeners()
                    raise UpdateFailed(f"HTTP error {response.status_code}")
               
                result = response.json()
                if not result.get('success', False):
                    msg = result.get('msg', '')
                    if 'token' in msg.lower():
                        self.access_token = None
                        self._token_expires_at = 0.0
                        return await self._async_update_data()
                    self.cloud_reachable = False
                    self.quota_exhausted = "quota" in msg.lower()
                    _LOGGER.info("Cloud API error (%s) — device online status unchanged", msg)
                    self.async_update_listeners()
                    raise UpdateFailed(f"API error: {msg}")
               
                properties = result.get('result', {}).get('properties', [])
                # The cloud poll gives the time the device last reported each
                # DP: feed the newest one to the online tracker.
                self.cloud_reachable = True
                self.quota_exhausted = False
                if properties:
                    latest_timestamp = max(prop.get('time', 0) for prop in properties)
                    self.online.note_cloud(latest_timestamp, time.time())
                else:
                    _LOGGER.info("Cloud returned no properties — online status unchanged")
                self._refresh_online_state()
                self._start_online_timer()

                self.async_update_listeners()
               
                data = {}
                for prop in properties:
                    code = prop['code']
                    data[code] = {
                        'value': prop.get('value'),
                        'timestamp': prop.get('time', 0),
                        'type': prop.get('type', ''),
                        'last_update': datetime.fromtimestamp(prop.get('time', 0) / 1000).strftime('%Y-%m-%d %H:%M:%S'),
                        'dp_id': prop.get('dp_id'),
                    }
                    # Cache raw-type DPs so raw-field sensors can find
                    # their source without an explicit `raw_source` in
                    # the model file.
                    if prop.get('type') == 'raw':
                        dp_id = prop.get('dp_id')
                        if dp_id is not None:
                            self.raw_code_by_dp_id[dp_id] = code
                self._carry_forward_missing(data)
                self._apply_sent_cache(data)
                return data

            except ConfigEntryAuthFailed:
                # _get_token raises this when the token endpoint rejects the
                # credentials (HTTP != 200 or success=false) — e.g. Tuya
                # refusing the account/IP. Folding it into UpdateFailed
                # silently marks every entity unavailable and the poll just
                # keeps retrying; letting it propagate starts HA's reauth
                # flow so the user actually sees why the data is gone.
                raise
            except Exception as err:
                self.cloud_reachable = False
                _LOGGER.info("Cloud request failed (%s) — device online status unchanged", err)
                self.async_update_listeners()
                raise UpdateFailed(f"Error: {str(err)}")
      
        else:
            if not self.local_device:
                raise UpdateFailed("Local device not initialized")

            # Periyodik status() burada duruyor çünkü bazı DP'ler (örn.
            # basit ayar değişiklikleri) cihaz tarafından proaktif push
            # edilmiyor — sadece _listen_loop'a güvenirsek o DP'lerin
            # gösterilen değeri yazdıktan sonra hiç güncellenmez, eski
            # değerde "takılı" kalmış gibi görünür. Asıl "No dps" hatasının
            # kaynağı bu periyodik çağrının kendisi değildi — aynı anda İKİ
            # farklı yerden (burası + _async_start_listener'ın kendi
            # async_refresh çağrısı) tetiklenen çakışan ilk-refresh'ti; o
            # zaten kaldırıldı (bkz. _async_start_listener). Kilit ve kısa
            # socket timeout'la birlikte, düzenli tek tek gelen bu
            # sorgular artık _listen_loop ile çakışmıyor.
            try:
                status = await self.hass.async_add_executor_job(self._local_status)
              
                if not status or 'dps' not in status:
                    # tinytuya reports a failure as a dict, not an exception,
                    # e.g. {"Error": "...", "Err": "905"}; the code tells a
                    # dropped connection (901/905) from a late (902) or
                    # undecodable (904/914) reply, so it goes in the log.
                    _LOGGER.warning(
                        "No 'dps' in status response (%s) - retrying once",
                        self._describe_local_failure(status),
                    )
                    await asyncio.sleep(1.0)
                    status = await self.hass.async_add_executor_job(self._local_status)
                  
                    if not status or 'dps' not in status:
                        reason = self._describe_local_failure(status)
                        self.is_online = False
                        _LOGGER.info("Online status değişti: OFFLINE (local status başarısız: %s)", reason)
                        self.async_update_listeners()
                        raise UpdateFailed(f"No 'dps' in local status response after retry ({reason})")
              
                self.online.note_local(time.time())
                self.is_online = True
                if self._previous_online != self.is_online:
                    _LOGGER.info("Online status değişti: ONLINE")
                    self._previous_online = self.is_online
               
                self.async_update_listeners()
               
                data = self._process_local_dps(status['dps'])
                self._apply_sent_cache(data)
                await self._async_request_hidden_dps(data)
                return data
          
            except TimeoutError as err:
                # Upstream #106: a socket-lock timeout means the device's
                # Wi-Fi module was briefly busy, not gone. With earlier data,
                # skip this poll and keep showing it.
                if self.data and "Local socket lock" in str(err):
                    _LOGGER.debug("Local poll skipped (%s), keeping last data", err)
                    return self.data
                self.is_online = False
                if self._previous_online != self.is_online:
                    _LOGGER.info("Online status değişti: OFFLINE (local exception: %s)", err)
                    self._previous_online = self.is_online
                self.async_update_listeners()
                raise UpdateFailed(f"Local error: {str(err)}")

            except Exception as err:
                self.is_online = False
                if self._previous_online != self.is_online:
                    _LOGGER.info("Online status değişti: OFFLINE (local exception: %s)", err)
                    self._previous_online = self.is_online
                self.async_update_listeners()
                raise UpdateFailed(f"Local error: {str(err)}")

    # ============================================================================
    # TÜM ENTITY'LER İÇİN TUYA DP ve CODE BİLGİLERİ
    # ============================================================================

    @property
    def dp_mapping_dict(self) -> dict:
        """DP ID → Code mapping (tinytuya tarzı)."""
        return self.dp_mapping

    def get_dp_id(self, code: str) -> int | None:
        """Verilen code için DP ID'yi döndürür."""
        if not self.dp_mapping:
            return None
        for dp_id, c in self.dp_mapping.items():
            if c == code:
                return dp_id
        return None

    def get_tuya_dp_info(self, code: str) -> dict:
        """Code için tam DP bilgilerini döndürür."""
        dp_id = self.get_dp_id(code)
        return {
            "code": code,
            "dp_id": dp_id,
        }

    # ============================================================================
    # DERIVED VALUES AND DEFROST
    # ============================================================================

    def converted_value(self, code: str):
        """Converted (scaled, calibrated) value of a model sensor, or the
        raw value of any other DP code; None when unknown.

        Formula sensors and the defrost heuristic read their inputs here,
        so a calibration offset on an input carries into what is derived
        from it (water_delta_t = Tout - Tin)."""
        if not self.data:
            return None
        sensor_configs = (self.model_mapping or {}).get("sensors", {})
        config = sensor_configs.get(code) or {}
        lookup = config.get("code", code)
        if lookup not in self.data:
            return None
        raw_value = (self.data[lookup] or {}).get("value")
        if raw_value is None:
            return None
        # Boolean DPs are usable formula inputs as 0/1. Strings pass
        # through (enum keys such as mode).
        if isinstance(raw_value, bool):
            raw_value = int(raw_value)
        elif not isinstance(raw_value, (int, float, str)):
            return None
        try:
            result = Conversion(config.get("conversion", "value")).convert(raw_value)
        except Exception:
            return None
        # Enum keys (operation mode) are formula inputs. Arithmetic
        # formulas still only accept numbers; a string makes eval fail
        # closed and the sensor reads unknown.
        if isinstance(result, str):
            return result
        if isinstance(result, bool) or not isinstance(result, (int, float)):
            return None
        offset = self.get_sensor_offset(code)
        if offset:
            result = round(result + offset, 6)
        return result

    @property
    def defrost_supported(self) -> bool:
        """True when there is any defrost source: an option entity, or a
        DEFROST_DETECTION dict in the model file."""
        return bool(
            getattr(self, "defrost_entity_id", None)
            or (getattr(self, "model_mapping", None) or {}).get("defrost_detection")
        )

    @property
    def defrost_source(self) -> str | None:
        if getattr(self, "defrost_entity_id", None):
            return SOURCE_ENTITY
        if (getattr(self, "model_mapping", None) or {}).get("defrost_detection"):
            return SOURCE_HEURISTIC
        return None

    def _defrost_detector_for_model(self) -> DefrostDetector | None:
        config = (getattr(self, "model_mapping", None) or {}).get("defrost_detection")
        if not config:
            return None
        detector = getattr(self, "_defrost_detector", None)
        if detector is None:
            detector = DefrostDetector(config)
            self._defrost_detector = detector
        return detector

    def _update_defrost(self, now: float | None = None) -> None:
        """Feed the heuristic one coordinator update (no-op without one)."""
        if getattr(self, "defrost_entity_id", None):
            return
        detector = self._defrost_detector_for_model()
        if detector is None:
            return
        detector.update(self.converted_value, time.monotonic() if now is None else now)

    @property
    def defrost_active(self) -> bool | None:
        """Whether the unit is defrosting: the option entity's state when
        one is set, the heuristic otherwise; None when unknown."""
        entity_id = getattr(self, "defrost_entity_id", None)
        if entity_id:
            hass = getattr(self, "hass", None)
            states = getattr(hass, "states", None)
            return external_state(states.get(entity_id) if states else None)
        detector = getattr(self, "_defrost_detector", None)
        return detector.active if detector is not None else None

    @property
    def defrost_confirmed(self) -> bool | None:
        detector = getattr(self, "_defrost_detector", None)
        if getattr(self, "defrost_entity_id", None) or detector is None:
            return None
        return detector.confirmed

    def async_update_listeners(self) -> None:
        """Advance the defrost heuristic on every data change, before the
        entities render, so they all see the same state."""
        try:
            self._update_defrost()
        except Exception as err:  # never let the heuristic break updates
            _LOGGER.debug("Defrost heuristic failed: %s", err)
        super().async_update_listeners()

    def get_sensor_offset(self, sensor_code: str) -> float | None:
        """User calibration offset for a temperature sensor, or None."""
        return self._sensor_offsets.get(sensor_code)

    def set_sensor_offset(self, sensor_code: str, offset: float | None) -> None:
        """Store (or clear) a temperature sensor's calibration offset.

        Re-renders the listeners so the affected sensor reflects the new
        offset immediately instead of waiting for the next poll.
        """
        if offset is None:
            self._sensor_offsets.pop(sensor_code, None)
        else:
            self._sensor_offsets[sensor_code] = offset
        self.async_update_listeners()

    @property
    def extra_tuya_info(self) -> dict:
        """Tüm entity'lerde kullanılabilecek genel Tuya bilgileri."""
        return {
            "model_id": self.model_id,
            "connection_type": self.connection_type,
            "device_id": self.device_id,
        }

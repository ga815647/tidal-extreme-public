"""Host settings and device HTTP fallbacks after the session owner has declined a request."""

import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse


def usb_status(handler, main):
    state, code = main.usb_urb_settings.request("status")
    try:
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        boot_id = ""
    handler._send_json(
        state, no_store=True, status=code, headers={"X-Tidal-Host-Boot": boot_id} if boot_id else None
    )


def _read_setting(handler):
    lengths = handler.headers.get_all("Content-Length", ())
    length = int(lengths[0]) if len(lengths) == 1 else 0
    if (
        not 0 < length <= 1024
        or handler.headers.get("Transfer-Encoding")
        or handler.headers.get_content_type() != "application/json"
    ):
        raise ValueError("invalid body")
    handler.connection.settimeout(5)
    return json.loads(handler.rfile.read(length))


def _validate_usb(broker, action, payload):
    if not isinstance(payload, dict):
        raise ValueError("invalid USB queue selection")
    if "profile" in payload:
        keys = {"profile", "expected_pending_profile"} if action == "save" else {"profile"}
        valid = all(isinstance(value, str) and value in broker.PROFILE_CAPS for value in payload.values())
    else:
        keys = {"cap", "expected_pending_cap"} if action == "save" else {"cap"}
        valid = all(type(value) is int and value in broker.ALLOWED_CAPS for value in payload.values())
    if not valid or set(payload) != keys:
        raise ValueError("invalid USB queue selection")


def handle_guarded_post(handler, main):
    """USB and WARP inspect origin and framing before reading any body."""
    if handler.path == "/api/system/usb-urb":
        action = "save"
    elif handler.path == "/api/system/usb-urb/reboot":
        action = "reboot"
    elif handler.path == "/api/settings/tidal-warp":
        action = None
    else:
        return False

    failure = {} if action else {"ok": False}
    host = handler.headers.get("Host", "").lower()
    origin = handler.headers.get("Origin")
    if handler.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none") or (
        origin and origin.lower() not in (f"http://{host}", f"https://{host}")
    ):
        handler._send_json({**failure, "error": "unauthorized"}, no_store=True, status=403)
        return True
    try:
        payload = _read_setting(handler)
        if action:
            _validate_usb(main.usb_urb_settings, action, payload)
    except (ValueError, OSError):
        handler._send_json({**failure, "error": "invalid_request"}, no_store=True, status=400)
        return True
    if action:
        state, status = main.usb_urb_settings.request(action, **payload)
    else:
        status, state = main._set_tidal_warp(payload)
    handler._send_json(state, no_store=True, status=status)
    return True


def handle_audio_get(handler, main):
    if handler.path == "/api/audio/output":
        if handler.headers.get("X-Srova-DAC-Demand") == "1":
            main._refresh_dac_observer(repair=True)
            main._dac_availability_watch.request_proof(fresh=True)
            cursor = handler._playback_response_cursor = main._playback_status_events.sample()
            handler._send_json({"dac_availability": main._cached_dac_availability(cursor)}, no_store=True)
        else:
            output = main._audio_output_settings_state()
            handler._send_json(output, no_store=True)
    elif handler.path == "/api/audio/devices":
        _devices(handler, main)
    else:
        return False
    return True


def _devices(handler, main):
    recommended_only = main._recommended_audio_outputs_only()
    all_devices = main._discover_audio_devices(include_other=True)
    devices = [device for device in all_devices if device.get("recommended") or not recommended_only]
    with main._AUDIO_OUTPUT_LOCK:
        output_selected = main._AUDIO_OUTPUT_SELECTED
        current_driver = main.ALSA_DRIVER
        current_device = main.ALSA_DEVICE
        current_name = main.ALSA_DAC_NAME
    current_info = (
        next(
            (device for device in all_devices if device.get("device") == current_device),
            None,
        )
        if output_selected
        else None
    )
    if current_info is not None and not main._discovered_audio_device_matches_saved_identity(
        current_info,
        current_name,
    ):
        current_info = None
    handler._send_json(
        {
            "devices": devices,
            "recommended_only": recommended_only,
            "warning_version": main._OTHER_AUDIO_OUTPUT_WARNING_VERSION,
            "current": {
                "output_selected": output_selected,
                "driver": current_driver,
                "device": current_device,
                "saved_dac_name": (current_name or current_device) if output_selected else "",
                "dac_name": (
                    current_info.get("name")
                    if current_info
                    else ((current_name or current_device) if output_selected else "")
                ),
                "available": bool(current_info),
                "recommended": bool(current_info and current_info.get("recommended")),
                "recommendation": (current_info.get("recommendation") if current_info else "unavailable"),
            },
        },
        no_store=True,
    )


def handle_network_get(handler, main, static_path):
    if static_path == "/api/network":
        handler._send_json(main._network_payload(), no_store=True)
    elif static_path == "/api/online-state":
        query = parse_qs(urlparse(handler.path).query)
        fresh = str((query.get("fresh") or [""])[0]).lower() in ("1", "true", "yes")
        handler._send_json(main._online_state_payload(force=fresh), no_store=True)
    else:
        return False
    return True


def handle_get(handler, main, static_path):
    if static_path == "/api/settings/tidal-storage":
        settings = main._tidal_storage_settings()
        handler._send_json(settings, no_store=True, status=200 if settings["ok"] else 500)
    elif static_path == "/api/settings/tidal-warp":
        with main._APP_SETTINGS_LOCK:
            state = main._tidal_warp_state()
        handler._send_json(state, no_store=True)
    elif static_path == "/api/settings/provider-radio":
        handler._send_json(main._provider_radio_visibility_settings(), no_store=True)
    elif static_path == "/api/settings/playlist-maintenance":
        state = main._playlist_maintenance_settings_state()
        response = {"ok": True}
        response.update(state)
        handler._send_json(response, no_store=True)
    else:
        return False
    return True


def storage_update(handler, main, payload):
    if handler.headers.get_content_type() != "application/json":
        handler._send_json({"ok": False, "error": "invalid_limits"}, no_store=True, status=400)
        return
    status, result = main._tidal_storage_update(payload, preview=handler.path.endswith("/preview"))
    handler._send_json(result, no_store=True, status=status)


def handle_post(handler, main, payload):
    if handler.path == "/api/settings/web-port":
        _save_target(handler, main, payload)
    elif handler.path == "/api/system/restart":
        target_port = main._SROVA_PENDING_PORT or main._load_srova_env_port() or main.HTTP_PORT
        data = main._network_payload(port=target_port, restart_required=True)
        data.update({"ok": True, "message": "Restarting TIDAL Extreme."})
        handler._send_json(data)
        main._restart_srova_service_later()
    elif handler.path == "/api/audio/device-filter":
        _save_filter(handler, main, payload)
    elif handler.path == "/api/audio/output":
        _save_output(handler, main, payload)
    else:
        return False
    return True


def _save_target(handler, main, payload):
    try:
        new_lan_address, new_port = main._write_srova_remote_target(
            payload.get("lan_address"), payload.get("port")
        )
        main._SROVA_RESTART_REQUIRED = new_port != int(main.HTTP_PORT)
        main._SROVA_PENDING_PORT = new_port
        data = main._network_payload(port=new_port, restart_required=main._SROVA_RESTART_REQUIRED)
        data.update(
            {
                "ok": True,
                "lan_address": new_lan_address,
                "message": "Target saved. Restart TIDAL Extreme for the new port to take effect."
                if main._SROVA_RESTART_REQUIRED
                else "Target saved. TIDAL Extreme is already using this port.",
            }
        )
        handler._send_json(data)
    except Exception as e:
        handler._send_json({"ok": False, "error": str(e)})


def _save_filter(handler, main, payload):
    try:
        state = main._set_recommended_audio_outputs_only(
            payload.get("recommended_only"),
            warning_acknowledged=payload.get("warning_acknowledged") is True,
            warning_version=payload.get("warning_version"),
        )
        response = {"ok": True}
        response.update(state)
        handler._send_json(response, no_store=True)
    except Exception as e:
        handler._send_json({"ok": False, "error": str(e)}, no_store=True)


def _save_output(handler, main, payload):
    try:
        locked = main._audio_output_locked_state()
        if locked.get("dac_locked"):
            handler._send_json({"error": "DAC is locked. Release DAC before changing output."})
            return
        driver = payload.get("alsa_driver", payload.get("driver", main.ALSA_DRIVER))
        device = payload.get("alsa_device", payload.get("device", main.ALSA_DEVICE))
        name = payload.get("dac_name", payload.get("name", ""))
        handler._send_json(main._set_audio_output_preference(driver, device, name))
    except Exception as e:
        handler._send_json({"error": str(e)})

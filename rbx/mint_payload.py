"""Build the JSON for GetSCMintDeployData and collect the assets to upload."""

import math

from rbx.exceptions import InvalidMintPayload


ALLOWED_KEYS = {
    "mint": (
        "Name", "MinterName", "Description", "SmartContractAsset", "IsPublic",
        "SmartContractUID", "Features", "MinterAddress", "IsMinter", "Properties", "SCVersion",
    ),
    "asset": ("AssetId", "Name", "AssetAuthorName", "Location", "Extension", "FileSize"),
    "feature": ("FeatureName", "FeatureFeatures"),
    0: (
        "Name", "Description", "IsDynamic", "EvolutionState", "IsCurrentState",
        "SmartContractAsset", "EvolveDate", "EvolveBlockHeight", "Properties",
    ),
    1: ("RoyaltyAmount", "RoyaltyPayToAddress", "RoyaltyType"),
    2: ("AssetId", "FileName", "AssetAuthorName", "Location", "Extension", "FileSize"),
    3: ("AssetName", "AssetTicker", "DepositAddress", "PublicKeyProofs", "ImageBase"),
    13: (
        "TokenName", "TokenTicker", "TokenDecimalPlaces", "TokenSupply", "TokenBurnable",
        "TokenVoting", "TokenMintable", "TokenImageURL", "TokenImageBase",
    ),
}


def _scalar(value, path):
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    raise InvalidMintPayload(f"{path} must be a JSON scalar.")


def _check_keys(data, kind, path):
    if not isinstance(data, dict):
        raise InvalidMintPayload(f"{path} must be an object.")
    for key in data:
        if key not in ALLOWED_KEYS[kind]:
            raise InvalidMintPayload(f"{path}.{key} is not an allowed key.")


def _feature(feature, path, uploads):
    _check_keys(feature, "feature", path)
    if len(feature) != len(ALLOWED_KEYS["feature"]):
        raise InvalidMintPayload(f"{path} must contain exactly FeatureName and FeatureFeatures.")
    kind = feature["FeatureName"]
    if type(kind) is not int or kind not in ALLOWED_KEYS:
        raise InvalidMintPayload(f"{path}.FeatureName must be an integer in 0, 1, 2, 3, 13.")

    value = feature["FeatureFeatures"]
    path += ".FeatureFeatures"
    if kind not in (0, 2):
        value = _object(value, kind, path, uploads)
    elif value is not None:
        if not isinstance(value, list):
            raise InvalidMintPayload(f"{path} must be a list or null.")
        value = [_object(item, kind, f"{path}[{i}]", uploads) for i, item in enumerate(value)]
    return {"FeatureName": kind, "FeatureFeatures": value}


def _object(data, kind, path, uploads):
    _check_keys(data, kind, path)
    result = {}
    if kind in ("asset", 2):
        name_key = "Name" if kind == "asset" else "FileName"
        name = data.get(name_key)
        if name is not None and not isinstance(name, str):
            raise InvalidMintPayload(f"{path}.{name_key} must be a string or null.")
        location = data.get("Location")
        if not isinstance(location, str):
            raise InvalidMintPayload(f"{path}.Location must be a string.")
        if location == "default":
            result["Location"] = "default"
        else:
            uploads.append((result, name, location))

    for key in ALLOWED_KEYS[kind]:
        if key not in data or key in ("SmartContractUID", "Location"):
            continue
        value = data[key]
        field = f"{path}.{key}"
        if key == "SmartContractAsset" and value is not None:
            value = _object(value, "asset", field, uploads)
        elif key == "Features" and value is not None:
            if not isinstance(value, list):
                raise InvalidMintPayload(f"{field} must be a list or null.")
            value = [_feature(item, f"{field}[{i}]", uploads) for i, item in enumerate(value)]
        elif key == "Properties" and value is not None:
            if not isinstance(value, dict) or not all(isinstance(k, str) for k in value):
                raise InvalidMintPayload(f"{field} must be an object with string keys or null.")
            value = {k: _scalar(v, f"{field}.{k}") for k, v in value.items()}
        else:
            value = _scalar(value, field)
        result[key] = value

    return result


def build_mint_payload(payload):
    uploads = []
    mint = _object(payload, "mint", "payload", uploads)
    return mint, uploads

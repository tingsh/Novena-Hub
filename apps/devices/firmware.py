from packaging.version import InvalidVersion, Version

from apps.devices.models import FirmwareRelease


def available_firmware_release(gateway):
    """Return the newest compatible stable release newer than the Gateway's reported version."""
    if not gateway.firmware_version:
        return None

    try:
        installed = Version(gateway.firmware_version.strip())
    except InvalidVersion:
        return None

    newest = None
    newest_version = installed
    for release in FirmwareRelease.objects.filter(is_active=True, channel="stable"):
        try:
            version = Version(release.version.strip())
            minimum = Version(release.minimum_gateway_version) if release.minimum_gateway_version else None
            maximum = Version(release.maximum_gateway_version) if release.maximum_gateway_version else None
        except InvalidVersion:
            continue
        if version <= newest_version or (minimum and installed < minimum) or (maximum and installed > maximum):
            continue
        newest = release
        newest_version = version
    return newest

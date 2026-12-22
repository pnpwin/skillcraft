"""Python contract shared by the standalone skill and native adapters.

Keep this module usable by the older Python that may start a Desktop hook.
Native adapters supply their own package root. The standalone skill never
looks for a .env in the project containing it.
"""

import os
import stat
import sys

# Portable copy of the packaged minimum for detached skills and scheduler
# snapshots. Reject mismatched package contents before selecting a runtime.
MINIMUM = (3, 14, 0)
REQUIRED = '.'.join(map(str, MINIMUM))
PACKAGE_ERROR = ('The SkillCraft package is missing a matching Python requirement. '
                 'Reinstall the SkillCraft plugin and restart the client.')


def valid_package(plugin):
    expected = f'SKILLCRAFT_MIN_PYTHON={REQUIRED}\n'.encode('ascii')
    try:
        fd = os.open(plugin / '.env', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            return (stat.S_ISREG(os.fstat(fd).st_mode)
                    and os.read(fd, len(expected) + 1) == expected)
        finally:
            os.close(fd)
    except OSError:
        return False


def supported(version):
    return version[:3] > MINIMUM or (
        version[:3] == MINIMUM and (len(version) == 3 or version[3] == 'final')
    )


def version_text(version):
    text = '.'.join(map(str, version[:3]))
    if len(version) >= 5 and version[3] != 'final':
        text += {'alpha': 'a', 'beta': 'b', 'candidate': 'rc'}[version[3]] + str(version[4])
    return text


def requirement(version):
    found = (f'Detected Python {version_text(version)}.' if version is not None
             else 'Could not verify the selected Python interpreter.')
    return f'Python {REQUIRED} or newer is required. {found}'


def notice(version, *, hermes=False, package_error=False):
    fix = ('Use a compatible Python for Hermes and restart Hermes.' if hermes else
           'Create a compatible virtual environment, set SKILLCRAFT_VENV to its absolute path '
           'in the client environment and restart the client.')
    detail = PACKAGE_ERROR if package_error else f'{requirement(version)} {fix}'
    versions = 'the Python versions' if version and not package_error else 'any known version'
    return (f'SkillCraft Learning is paused. {detail} '
            'In your reply to this turn only, briefly tell the user in their language what failed, '
            f'{versions} and how to fix it. Continue their request. '
            'Do not repeat this notice from conversation history.')


def require_supported():
    if not supported(sys.version_info):
        raise SystemExit(f'SkillCraft requires a compatible interpreter. {requirement(sys.version_info)}')


if __name__ == '__main__':
    require_supported()
    print(f'SkillCraft supports this Python {version_text(sys.version_info)} (minimum {REQUIRED}).')

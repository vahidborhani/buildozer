''' Android target, based on python-for-android project '''

import os
import sys
if sys.platform == 'win32' and not os.getenv("KIVY_WIN32_ANDROID_EXPERIMENTAL"):
    raise NotImplementedError('Windows platform not yet working for Android')

from platform import uname
WSL = 'microsoft' in uname()[2].lower()
ANDROID_API = '36'
ANDROID_MINAPI = '24'
APACHE_ANT_VERSION = '1.9.4'

# This constant should *not* be updated, it is used only in the case
# that python-for-android cannot provide a recommendation, which in
# turn only happens if the python-for-android is old and probably
# doesn't support any newer NDK.
DEFAULT_ANDROID_NDK_VERSION = '28c'

import ast
from glob import glob
import io
from os import environ
from os.path import exists, join, realpath, expanduser, basename, relpath
from platform import architecture
import re
import shlex
from shutil import which
from sys import platform, executable
from time import sleep
import traceback

import packaging.version
import pexpect

import buildozer.buildops as buildops
from buildozer.exceptions import BuildozerException
from buildozer.logger import USE_COLOR
from buildozer.target import Target
from packaging.version import parse

# buildozer.spec tokens that used to exist but are now ignored
DEPRECATED_TOKENS = (
    ('app', 'android.sdk'),
)

# Default SDK tag to download. This is not a configurable option
# because it doesn't seem to matter much, it is normally correct to
# download once then update all the components as buildozer already
# does.
DEFAULT_SDK_TAG = '6514223'
DEFAULT_ARCHS = ['arm64-v8a', 'armeabi-v7a']
MSG_P4A_RECOMMENDED_NDK_ERROR = (
    "WARNING: Unable to find recommended Android NDK for current "
    "installation of python-for-android, defaulting to the default "
    "version r{android_ndk}".format(android_ndk=DEFAULT_ANDROID_NDK_VERSION)
)


class TargetAndroid(Target):
    targetname = 'android'
    p4a_directory_name = "python-for-android"
    p4a_fork = 'kivy'
    p4a_branch = 'master'
    p4a_commit = 'HEAD'
    p4a_recommended_ndk_version = None
    extra_p4a_args = ''

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.artifact_format = 'apk'
        self._serials = None

        if self.buildozer.config.has_option(
            "app", "android.arch"
        ) and not self.buildozer.config.has_option("app", "android.archs"):
            self.logger.error("`android.archs` not detected, instead `android.arch` is present.")
            self.logger.error("`android.arch` will be removed and ignored in future.")
            self.logger.error("If you're seeing this error, please migrate to `android.archs`.")
            self._archs = self.buildozer.config.getlist(
                'app', 'android.arch', DEFAULT_ARCHS
            )
        else:
            self._archs = self.buildozer.config.getlist(
                'app', 'android.archs', DEFAULT_ARCHS
            )

        self._build_dir = join(
            self.buildozer.platform_dir,
            'build-{}'.format(self.archs_snake)
        )
        executable = sys.executable or 'python'
        self._p4a_cmd = [executable, "-m", "pythonforandroid.toolchain"]
        self._p4a_bootstrap = self.buildozer.config.get(
            'app', 'p4a.bootstrap', fallback='sdl2'
        )
        color = 'always' if USE_COLOR else 'never'
        self.extra_p4a_args = [
            f"--color={color}",
            f"--storage-dir={self._build_dir}"
        ]

        # minapi should match ndk-api, so can use the same default if
        # nothing is specified
        ndk_api = self.buildozer.config.get(
            'app', 'android.ndk_api', fallback=self.android_minapi
        )
        self.extra_p4a_args.append(f"--ndk-api={ndk_api}")

        hook = self.buildozer.config.get("app", "p4a.hook", fallback=None)
        if hook is not None:
            self.extra_p4a_args.append(f"--hook={realpath(expanduser(hook))}")

        port = self.buildozer.config.get('app', 'p4a.port', fallback=None)
        if port is not None:
            self.extra_p4a_args.append(f"--port={port}")

        setup_py = self.buildozer.config.get('app', 'p4a.setup_py', fallback=False)
        if setup_py:
            self.extra_p4a_args.append("--use-setup-py")
        else:
            self.extra_p4a_args.append("--ignore-setup-py")

        activity_class_name = self.buildozer.config.get(
            'app', 'android.activity_class_name',
            fallback='org.kivy.android.PythonActivity'
        )
        if activity_class_name != 'org.kivy.android.PythonActivity':
            self.extra_p4a_args.append(f"--activity-class-name={activity_class_name}")

        if self.logger.log_level >= 2:
            self.extra_p4a_args.append("--debug")

        user_extra_p4a_args = self.buildozer.config.get(
            'app', 'p4a.extra_args', fallback=""
        )
        self.extra_p4a_args.extend(shlex.split(user_extra_p4a_args))

        self.warn_on_deprecated_tokens()

    def warn_on_deprecated_tokens(self):
        for section, token in DEPRECATED_TOKENS:
            value = self.buildozer.config.get(section, token, fallback=None)
            if value is not None:
                error = (
                    'WARNING: Config token {} {} is deprecated and ignored, '
                    'but you set value {}'
                ).format(section, token, value)
                self.logger.error(error)

    def _p4a(self, cmd, env, **kwargs):
        kwargs.setdefault('cwd', self.p4a_dir)
        return buildops.cmd(
            [*self._p4a_cmd, *cmd, *self.extra_p4a_args],
            env=env, **kwargs
        )

    @property
    def p4a_dir(self):
        """The directory where python-for-android is/will be installed."""
        # Default p4a dir
        p4a_dir = join(self.buildozer.platform_dir, self.p4a_directory_name)

        # Possibly overridden by user setting
        system_p4a_dir = self.buildozer.config.get(
            'app', 'p4a.source_dir', fallback=None
        )
        if system_p4a_dir:
            p4a_dir = expanduser(system_p4a_dir)

        return p4a_dir

    @property
    def p4a_recommended_android_ndk(self):
        """
        Return the p4a's recommended android's NDK version, depending on the
        p4a version used for our buildozer build. In case that we don't
        find it, we will return the buildozer's recommended one, defined
        by global variable `DEFAULT_ANDROID_NDK_VERSION`.
        """
        # make sure to read p4a version only the first time
        if self.p4a_recommended_ndk_version is not None:
            return self.p4a_recommended_ndk_version

        # check p4a's recommendation file, and in case that exists find the
        # recommended android's NDK version, otherwise return buildozer's one
        ndk_version = DEFAULT_ANDROID_NDK_VERSION
        rec_file = join(self.p4a_dir, "pythonforandroid", "recommendations.py")
        if not os.path.isfile(rec_file):
            self.logger.error(MSG_P4A_RECOMMENDED_NDK_ERROR)
            return ndk_version

        for line in open(rec_file, "r"):
            if line.startswith("RECOMMENDED_NDK_VERSION ="):
                ndk_version = line.replace("RECOMMENDED_NDK_VERSION =", "")
                # clean version of unwanted characters
                for i in {"'", '"', "\n", " "}:
                    ndk_version = ndk_version.replace(i, "")
                self.logger.info(
                    "Recommended android's NDK version by p4a is: {}".format(
                        ndk_version
                    )
                )
                self.p4a_recommended_ndk_version = ndk_version
                break

        return ndk_version

    def _sdkmanager(self, *args, **kwargs):
        """Call the sdkmanager in our Android SDK with the given arguments."""
        # Use the android-sdk dir as cwd by default
        android_sdk_dir = self.android_sdk_dir
        kwargs['cwd'] = kwargs.get('cwd', android_sdk_dir)

        command = [
            self.sdkmanager_path,
            f"--sdk_root={android_sdk_dir}",
            *args
        ]

        # Attempt to pass proxy settings to sdkmanager
        for key in ['HTTP_PROXY', 'http_proxy', 'HTTPS_PROXY', 'https_proxy']:
            try:
                host, port = os.environ.get(key).split(':')[-2:]
                command.extend([
                    '--proxy=http',
                    f'--proxy_host={host.strip("/")}',
                    f'--proxy_port={port}'
                ])
                break
            except Exception:
                pass

        if kwargs.pop('return_child', False):
            return buildops.cmd_expect(
                command, env=self.buildozer.environ, **kwargs
            )
        else:
            kwargs['get_stdout'] = kwargs.get('get_stdout', True)
            return buildops.cmd(
                command, env=self.buildozer.environ, **kwargs
            )

    @property
    def android_ndk_version(self):
        return self.buildozer.config.get(
            'app', 'android.ndk', fallback=self.p4a_recommended_android_ndk
        )

    @property
    def android_api(self):
        return self.buildozer.config.get(
            'app', 'android.api', fallback=ANDROID_API
        )

    @property
    def android_minapi(self):
        return self.buildozer.config.get(
            'app', 'android.minapi', fallback=ANDROID_MINAPI
        )

    @property
    def android_sdk_dir(self):
        directory = expanduser(
            self.buildozer.config.get('app', 'android.sdk_path', fallback='')
        )
        if directory:
            return realpath(directory)
        return join(self.buildozer.global_platform_dir, 'android-sdk')

    @property
    def android_ndk_dir(self):
        directory = expanduser(
            self.buildozer.config.get('app', 'android.ndk_path', fallback='')
        )
        if directory:
            return realpath(directory)
        version = self.buildozer.config.get(
            'app', 'android.ndk', fallback=self.android_ndk_version
        )
        return join(
            self.buildozer.global_platform_dir,
            'android-ndk-r{0}'.format(version)
        )

    @property
    def apache_ant_dir(self):
        directory = expanduser(
            self.buildozer.config.get('app', 'android.ant_path', fallback='')
        )
        if directory:
            return realpath(directory)
        version = self.buildozer.config.get(
            'app', 'android.ant', fallback=APACHE_ANT_VERSION
        )
        return join(
            self.buildozer.global_platform_dir,
            'apache-ant-{0}'.format(version)
        )

    def _android_list_build_tools_versions(self):
        available_packages = self._sdkmanager('--list')
        lines = available_packages[0].split('\n')
        build_tools_versions = []
        for line in lines:
            if not line.strip().startswith('build-tools;'):
                continue
            package_name = line.strip().split(' ')[0]
            assert package_name.count(';') == 1, (
                'could not parse package "{}"'.format(package_name)
            )
            version = package_name.split(';')[1]
            # Store both the parsed Version (for comparison) and the raw string
            build_tools_versions.append((parse(version), version))
        return build_tools_versions

    def _android_update_sdk(self, *sdkmanager_commands):
        """Update the tools and package-tools if possible"""
        auto_accept_license = self.buildozer.config.getboolean(
            'app', 'android.accept_sdk_license', fallback=False
        )

        kwargs = {}
        if auto_accept_license:
            kwargs["return_child"] = True
        else:
            kwargs['show_output'] = True

        ret_child = self._sdkmanager(*sdkmanager_commands, **kwargs)
        if auto_accept_license:
            while ret_child.isalive():
                pexp_match = ret_child.expect(
                    ["(y/N)", pexpect.EOF, pexpect.TIMEOUT], timeout=300
                )
                if pexp_match == 0:
                    ret_child.sendline("y")

    def _read_version_subdir(self, *args):
        versions = []
        if not os.path.exists(join(*args)):
            self.logger.debug('build-tools folder not found {}'.format(
                join(*args)
            ))
            return parse("0")

        for v in os.listdir(join(*args)):
            try:
                versions.append(parse(v))
            except Exception:
                pass

        if not versions:
            self.logger.error(
                'Unable to find the latest version for {}'.format(join(*args))
            )
            return parse("0")

        return max(versions)

    def _find_latest_package(self, packages, key):
        package_versions = []
        for p in packages:
            if not p.startswith(key):
                continue
            version_string = p.split(key)[-1]
            version = parse(version_string)
            package_versions.append(version)

        if not package_versions:
            return
        return max(package_versions)

    def _install_android_packages(self):
        # if any of these values change into the buildozer.spec, retry the
        # update
        cache_key = 'android:sdk_installation'
        cache_value = [
            self.android_api,
            self.android_minapi,
            self.android_ndk_version,
            self.android_sdk_dir,
            self.android_ndk_dir
        ]
        if self.buildozer.state.get(cache_key, None) == cache_value:
            return True

        # 1. update the platform-tools package if needed
        skip_upd = self.buildozer.config.getboolean(
            'app', 'android.skip_update', fallback=False
        )
        if not skip_upd:
            self.logger.info('Installing/updating SDK platform tools if necessary')
            # just calling sdkmanager with the items will install them if necessary
            self._android_update_sdk('platform-tools')
            self._android_update_sdk('--update')
        else:
            self.logger.info('Skipping Android SDK update due to spec file setting')
            self.logger.info(
                'Note: this also prevents installing missing SDK components'
            )

        # 2. install the latest build tool
        self.logger.info('Updating SDK build tools if necessary')
        installed_v_build_tools = self._read_version_subdir(
            self.android_sdk_dir, 'build-tools'
        )
        available_v_build_tools = self._android_list_build_tools_versions()

        if not available_v_build_tools:
            self.logger.error('Did not find any build tools available to download')

        # Pick the highest version based on the parsed Version object,
        # but keep the original string for the sdkmanager command.
        latest_parsed, latest_raw = max(
            available_v_build_tools, key=lambda x: x[0]
        )
        if latest_parsed > installed_v_build_tools:
            if not skip_upd:
                self._android_update_sdk(f"build-tools;{latest_raw}")
            installed_v_build_tools = latest_parsed
        else:
            self.logger.info(
                'Skipping update to build tools {} due to spec setting'.format(
                    latest_raw
                )
            )

        # 2. check aidl can be run
        self._check_aidl(installed_v_build_tools)

        # 3. finally, install the android for the current api
        self.logger.info('Downloading platform api target if necessary')
        android_platform = join(
            self.android_sdk_dir, 'platforms',
            'android-{}'.format(self.android_api)
        )
        if not buildops.file_exists(android_platform):
            if not skip_upd:
                self._sdkmanager(f"platforms;android-{self.android_api}")
            else:
                self.logger.info(
                    'Skipping install API {} platform tools due to spec setting'.format(
                        self.android_api
                    )
                )

        self.logger.info('Android packages installation done.')
        self.buildozer.state[cache_key] = cache_value
        self.buildozer.state.sync()

    def _check_aidl(self, v_build_tools):
        self.logger.debug('Check that aidl can be executed')
        v_build_tools = self._read_version_subdir(
            self.android_sdk_dir, 'build-tools'
        )
        aidl_cmd = join(
            self.android_sdk_dir, 'build-tools', str(v_build_tools), 'aidl'
        )
        buildops.checkbin('Aidl', aidl_cmd)
        returncode = buildops.cmd(
            [aidl_cmd], break_on_error=False, show_output=False,
            env=self.buildozer.environ
        ).return_code
        if returncode != 1:
            self.logger.error('Aidl cannot be executed')
            if architecture()[0] == '64bit':
                self.logger.error('')
                self.logger.error(
                    'You might have missed to install 32bits libs'
                )
                self.logger.error(
                    'Check https://buildozer.readthedocs.org/en/latest/installation.html'
                )
                self.logger.error('')
            else:
                self.logger.error('')
                self.logger.error(
                    'In case of a bug report, please add a full log with log_level = 2'
                )
                self.logger.error('')
            raise BuildozerException()

    def install_platform(self):
        self._install_p4a()
        self._install_apache_ant()
        self._install_android_sdk()
        self._install_android_ndk()
        self._install_android_packages()
        # ultimate ...

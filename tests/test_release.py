from io import BytesIO
from pathlib import Path
from subprocess import CalledProcessError
from unittest import TestCase
from unittest.mock import MagicMock, call, patch
from zipfile import ZipFile

from scripts import release


def wheel_metadata(name: str, version: str) -> ZipFile:
    data = BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr("fixture.dist-info/METADATA", f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\n\n")
    return ZipFile(data)


class ReleaseTests(TestCase):
    def test_tag_selects_one_package(self):
        for package in sorted(release.PACKAGES):
            with self.subTest(package=package):
                self.assertEqual(release.release_target(f"{package}/v1.2.3.4"), (package, "1.2.3.4"))
        self.assertEqual(release.release_target("mcp-hmr/v1.2.3rc1"), ("mcp-hmr", "1.2.3rc1"))

    def test_malformed_and_unknown_tags(self):
        for tag in ("v1.2.3", "unknown/v1.2.3", "textual-hmr/v1.2.3", "mcp-hmr/1.2.3", "mcp-hmr/v", "mcp-hmr/v1..2", "mcp-hmr/v1/2", "mcp-hmr/v1.2\n"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                release.release_target(tag)

    def test_actual_metadata_matches_dynamic_package(self):
        with wheel_metadata("mcp_hmr", "0.7.2") as archive:
            release.verify_metadata(archive, "mcp-hmr", "0.7.2")

    def test_rejects_wrong_metadata(self):
        for name, version in (("uvicorn-hmr", "0.7.2"), ("mcp-hmr", "0.7.3"), ("mcp-hmr", "0.7.2\nVersion: 0.7.2")):
            with self.subTest(name=name, version=version), wheel_metadata(name, version) as archive, self.assertRaises(ValueError):
                release.verify_metadata(archive, "mcp-hmr", "0.7.2")

    def test_rejects_ambiguous_or_missing_wheels(self):
        dist = MagicMock(spec=Path)
        for names in ([], [Path("one.whl"), Path("two.whl")]):
            with self.subTest(names=names), self.assertRaises(ValueError):
                dist.glob.return_value = names
                release.verified_wheel(dist, "mcp-hmr", "0.7.2")

    def test_verifies_single_built_wheel(self):
        dist = MagicMock(spec=Path)
        wheel = Path("mcp_hmr-0.7.2-py3-none-any.whl")
        dist.glob.return_value = [wheel]
        with patch.object(release, "ZipFile", return_value=wheel_metadata("mcp-hmr", "0.7.2")) as open_wheel:
            self.assertEqual(release.verified_wheel(dist, "mcp-hmr", "0.7.2"), wheel)
        open_wheel.assert_called_once_with(wheel)
        with patch.object(release, "ZipFile", return_value=wheel_metadata("mcp-hmr", "0.7.3")), self.assertRaises(ValueError):
            release.verified_wheel(dist, "mcp-hmr", "0.7.2")

    def test_selected_package_must_match_tag(self):
        with patch.object(release, "run") as command, self.assertRaises(ValueError):
            release.publish("mcp-hmr/v0.7.2", "uvicorn-hmr")
        command.assert_not_called()

    def test_only_verified_wheel_is_published_and_errors_propagate(self):
        wheel = Path("dist/mcp_hmr-0.7.2-py3-none-any.whl")
        with (
            patch.object(release, "TemporaryDirectory") as directory,
            patch.object(release, "verified_wheel", return_value=wheel) as verify,
            patch.object(release, "run") as command,
        ):
            directory.return_value.__enter__.return_value = "dist"
            release.publish("mcp-hmr/v0.7.2", "mcp-hmr")
            build = call(["uv", "build", "packages/mcp-hmr", "--wheel", "--out-dir", "dist"], check=True)
            upload = call(["uv", "publish", str(wheel)], check=True)
            self.assertEqual(command.call_args_list, [build, upload])
            verify.assert_called_once_with(Path("dist"), "mcp-hmr", "0.7.2")

            command.reset_mock()
            command.side_effect = [None, CalledProcessError(2, ["uv", "publish"])]
            with self.assertRaises(CalledProcessError):
                release.publish("mcp-hmr/v0.7.2", "mcp-hmr")
            self.assertEqual(command.call_args_list, [build, upload])

            command.reset_mock()
            command.side_effect = None
            verify.side_effect = ValueError("wrong wheel")
            with self.assertRaises(ValueError):
                release.publish("mcp-hmr/v0.7.2", "mcp-hmr")
            self.assertEqual(command.call_args_list, [build])

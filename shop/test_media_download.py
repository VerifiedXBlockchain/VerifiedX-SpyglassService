import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import call, patch

from django.test import TestCase, override_settings
from django.utils import timezone

from rbx.models import Nft
from shop import media, tasks


CONTRACT = "0123456789abcdef0123456789ABCDEF:123"
FOLDER = "/a/Assets"


@override_settings(RBX_SHOP_ASSETS_FOLDER_PATH=FOLDER, AWS_BUCKET_NFT_ASSETS="nft")
class MediaDownloadTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        settings = self.settings(RBX_TEMP_PATH=temp.name)
        settings.enable()
        self.addCleanup(settings.disable)
        ssh = patch.object(media.paramiko, "SSHClient")
        self.connect = ssh.start()
        self.addCleanup(ssh.stop)
        self.ssh = self.connect.return_value
        self.sftp = self.ssh.open_sftp.return_value
        self.sftp.normalize.side_effect = lambda path: path
        self.sftp.get.side_effect = lambda remote, local: Path(local).write_bytes(b"image")
        upload = patch.object(
            tasks, "upload_to_s3",
            side_effect=lambda sc, path, bucket: f"https://cdn.example/{Path(path).name}",
        )
        self.upload = upload.start()
        self.addCleanup(upload.stop)

    def make_nft(self, primary, multi=(), phases=(), identifier=CONTRACT):
        features = [
            {"FeatureName": 2, "FeatureFeatures": [{"FileName": name} for name in multi]},
            {"FeatureName": 0, "FeatureFeatures": [{"SmartContractAsset": None}] + [
                {"SmartContractAsset": {"Name": name}} for name in phases
            ]},
        ]
        return Nft.objects.create(
            identifier=identifier, primary_asset_name=primary, primary_asset_size=1,
            smart_contract_data=json.dumps({"SmartContractMain": {"Features": features}}),
            minted_at=timezone.now(), asset_urls={"old": "saved"},
        )

    @override_settings(AWS_ACCESS_KEY="test", AWS_SECRET_KEY="test")
    def test_asset_with_the_key_file_name_keeps_its_name_and_content(self):
        key = self.temp / "id_rsa"
        key.write_bytes(b"key")
        nft = self.make_nft(key.name)
        self.upload.side_effect = media.upload_to_s3
        uploaded = {}

        def upload_file(path, bucket, name, **kwargs):
            uploaded[name] = Path(path).read_bytes()

        with self.settings(RBX_WALLET_SSH_KEY_PATH=str(key)), patch.object(media.boto3, "client") as s3:
            s3.return_value.upload_file.side_effect = upload_file
            tasks.remote_nft_media_to_urls(CONTRACT)

        name = f"{CONTRACT.replace(':', '')}/{key.name}"
        nft.refresh_from_db()
        self.assertEqual(key.read_bytes(), b"key")
        self.assertEqual(uploaded, {name: b"image"})
        self.assertEqual(nft.asset_urls, {key.name: f"https://nft.s3.amazonaws.com/{name}"})
        self.assertEqual(list(self.temp.iterdir()), [key])

    def test_same_name_on_two_contracts_uses_distinct_download_folders(self):
        for identifier in (CONTRACT, CONTRACT + "4"):
            self.make_nft("image.png", identifier=identifier)
            tasks.remote_nft_media_to_urls(identifier)
        first, second = [Path(download.args[1]) for download in self.sftp.get.call_args_list]
        self.assertNotEqual(first.parent, second.parent)
        for path in (first, second):
            self.assertEqual(path.parent.parent, self.temp)
            self.assertEqual(path.name, "image.png")
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_partial_download_is_removed_on_failure(self):
        def partial_download(remote, local):
            Path(local).write_bytes(b"partial")
            raise OSError

        self.make_nft("image.png")
        self.sftp.get.side_effect = partial_download
        with self.assertRaises(OSError):
            tasks.remote_nft_media_to_urls(CONTRACT)
        self.upload.assert_not_called()
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_download_is_removed_on_upload_failure(self):
        self.make_nft("image.png")
        self.upload.side_effect = OSError
        with self.assertRaises(OSError):
            tasks.remote_nft_media_to_urls(CONTRACT)
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_invalid_contract_ids_are_skipped(self):
        for sc_id in (
            None, 1, "", CONTRACT[1:], "0" + CONTRACT, "g" + CONTRACT[1:], CONTRACT + "\n",
            CONTRACT.replace(":", ""), CONTRACT[:-3], CONTRACT[:-3] + "１２３", CONTRACT + "/x",
        ):
            with self.subTest(sc_id=sc_id), self.assertLogs(level="WARNING"), self.assertNumQueries(0):
                tasks.remote_nft_media_to_urls(sc_id)
        self.connect.assert_not_called()
        self.upload.assert_not_called()

    def test_empty_primary_name_without_contract_data_is_skipped(self):
        nft = self.make_nft("")
        Nft.objects.filter(pk=CONTRACT).update(smart_contract_data="")
        with self.assertLogs(level="WARNING"):
            tasks.remote_nft_media_to_urls(CONTRACT)
        self.connect.assert_not_called()
        self.upload.assert_not_called()
        self.assertEqual(Nft.objects.get(pk=CONTRACT).asset_urls, nft.asset_urls)

    def test_no_valid_names_leaves_the_row_unchanged(self):
        nft = self.make_nft("", [None, 3, "a/b"], ["a..b", "name."])
        with self.assertLogs(level="WARNING"):
            tasks.remote_nft_media_to_urls(CONTRACT)
        self.connect.assert_not_called()
        self.upload.assert_not_called()
        saved = Nft.objects.get(pk=CONTRACT)
        self.assertEqual(saved.asset_urls, nft.asset_urls)
        self.assertEqual(saved.updated_at, nft.updated_at)

    def test_valid_names_are_handled_in_each_slot(self):
        self.make_nft("image.png", ["bad:name", "extra.png", False], ["", "phase.png"])
        with self.assertLogs(level="WARNING"):
            tasks.remote_nft_media_to_urls(CONTRACT)
        names = ["image.png", "extra.png", "phase.png"]
        folder = f"{FOLDER}/{CONTRACT.replace(':', '')}"
        for name, download, upload in zip(
            names, self.sftp.get.call_args_list, self.upload.call_args_list, strict=True
        ):
            local = download.args[1]
            self.assertEqual(Path(local).name, name)
            self.assertEqual(download, call(f"{folder}/{name}", local))
            self.assertEqual(upload, call(CONTRACT, local, bucket="nft"))
        self.assertEqual(Nft.objects.get(pk=CONTRACT).asset_urls, {
            name: f"https://cdn.example/{name}" for name in names
        })
        self.assertEqual(self.ssh.close.call_count, len(names))

    def test_resolved_file_inside_a_symlinked_folder(self):
        source = f"{FOLDER}/sc/image.png"
        target = "/data/files/sc/original.png"
        self.sftp.normalize.side_effect = {FOLDER: "/data/files", source: target}.__getitem__
        local = media.scp_down_file(source, str(self.temp))
        self.assertEqual(local, str(self.temp / "image.png"))
        self.assertEqual(Path(local).read_bytes(), b"image")
        self.sftp.get.assert_called_once_with(target, local)
        self.ssh.close.assert_called_once()

    def test_folder_and_outside_paths_are_refused_before_download(self):
        source = f"{FOLDER}/sc/image.png"
        for target in (FOLDER, "/a/Assets2/image.png", "/a/Assets/../image.png", "/elsewhere/image.png"):
            self.sftp.normalize.side_effect = {FOLDER: FOLDER, source: target}.__getitem__
            with self.subTest(target=target), self.assertRaises(ValueError):
                media.scp_down_file(source, str(self.temp))
            self.ssh.close.assert_called_once()
            self.ssh.close.reset_mock()
        self.sftp.get.assert_not_called()
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_ssh_is_closed_on_failure(self):
        for operation in (self.sftp.get, self.sftp.normalize, self.ssh.connect):
            operation.side_effect = OSError
            with self.assertRaises(OSError):
                media.scp_down_file(f"{FOLDER}/image.png", str(self.temp))
            self.ssh.close.assert_called_once()
            self.ssh.close.reset_mock()

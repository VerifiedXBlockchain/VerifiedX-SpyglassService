class RBXException(Exception):
    pass


class InvalidNodePath(Exception):
    pass


class InvalidMintPayload(Exception):
    pass


class UnsafeAssetFileName(Exception):
    """An NFT asset name the CLI would refuse as a file name (VX-04)."""

    def __init__(self, file_name: str):
        self.file_name = file_name
        super().__init__(
            f"Asset file name {file_name!r} is not a plain file name: it must not "
            "contain '/', '\\', ':', '..' or control characters, or end with a "
            "space or a dot."
        )


class UnsafeContractUid(Exception):
    """A mint payload that names its own contract UID.

    The node names the contract's asset folder after the UID without checking
    it, so a UID like "../../../../home/ubuntu/.ssh" writes the uploaded asset
    anywhere the node user can write (how spyglass-2 was entered on 2026-12-06).
    A new mint never needs one: the node generates it.
    """

    def __init__(self, contract_uid):
        self.contract_uid = contract_uid
        super().__init__(
            "A mint must not name its SmartContractUID; the node generates it."
        )

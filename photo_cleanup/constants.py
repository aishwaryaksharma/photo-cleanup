"""Tunable defaults for duplicate grouping.

Distances are Hamming distances on a 64-bit perceptual hash.
0 means the resized pictures look identical. 64 means nothing in common.
"""

# Group photos taken at any time when they look this similar.
# Random collisions at this distance are effectively impossible at 125k photos.
# Real lookalikes (same shot, resized or recompressed) land here.
DEFAULT_GLOBAL_THRESHOLD = 6

# Also group photos taken close together when they differ by at most this much
# (bursts, blinks, the same framing pressed a few times).
DEFAULT_NEAR_THRESHOLD = 10

# Photos whose distance to the kept photo is at or below this are treated as
# the same picture and can be moved without a visual review. Higher distances
# are held back for the HTML review.
DEFAULT_TRUST_DISTANCE = 4

# Capture times at most this many seconds apart can form a near-duplicate group.
DEFAULT_TIME_WINDOW = 180

# Cap comparisons inside a crowded time window. Union-find still chains a long
# burst as long as consecutive shots are similar.
DEFAULT_MAX_NEIGHBORS = 80

# A timestamp shared by more files than this is a bulk copy, not a burst.
# Those files are not linked by time.
DEFAULT_MAX_SHARED_TIMESTAMP = 200

# One photo that never finishes (a damaged file stuck in the decoder, or a
# cloud placeholder that will not download) used to freeze the whole run.
# After this many seconds that file is recorded as unreadable and left in place.
FINGERPRINT_TIMEOUT_SECONDS = 60

# Print the path once a photo has been open this long, so a slow file is visible
# before the timeout.
FINGERPRINT_STALL_NOTICE_SECONDS = 20

GLOBAL_THRESHOLD_LIMIT = 16
NEAR_THRESHOLD_LIMIT = 24

GENERATED_MARKER = ".photoclean-generated"

IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".jpe",
    ".jfif",
    ".png",
    ".webp",
    ".gif",
    ".bmp",
    ".tif",
    ".tiff",
    ".heic",
    ".heif",
    ".avif",
}

VIDEO_EXTENSIONS = {
    ".3g2",
    ".3gp",
    ".asf",
    ".avi",
    ".divx",
    ".f4v",
    ".flv",
    ".m2ts",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp4",
    ".mpeg",
    ".mpg",
    ".mts",
    ".ogv",
    ".rm",
    ".rmvb",
    ".ts",
    ".vob",
    ".webm",
    ".wmv",
    ".nef",
}

SKIP_DIR_NAMES = {
    ".git",
    ".svn",
    "@eadir",
    "__macosx",
    "node_modules",
    "$recycle.bin",
    "system volume information",
}

TRUSTED_REASONS = ("exact_duplicate", "lower_resolution", "similar_duplicate")
REVIEW_REASONS = ("near_duplicate",)

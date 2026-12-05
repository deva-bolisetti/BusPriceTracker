"""Run the shared fare tracker using the Apify actor."""

from tracker_direct import main


if __name__ == "__main__":
    main(force_apify=True)

"""Remove the panel password from the command line (for the case that it is forgotten and Telegram is not set up):

    docker exec CCTV-SYSTEM python -m app.resetpw

The panel is open again afterwards; set a new password on the Security page.
"""
from . import auth, config


def main():
    a = auth.Auth(config.AUTH_PATH)
    if not a.enabled():
        print("No password is set. Nothing to do.")
        return
    a.disable()
    print("The panel password was removed. Open the panel and set a new one on the Security page.")


if __name__ == "__main__":
    main()

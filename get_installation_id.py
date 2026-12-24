"""Grab your Truecaller installation ID locally.

Usage:
    pip install truecallerpy
    python get_installation_id.py

Then paste the printed ID into FALLBACK_INSTALLATION_ID in main.py,
or add it as TRUECALLER_INSTALLATION_ID in Vercel env vars.
"""
import shutil
import subprocess
import sys


def main():
    # Try the Python API first
    try:
        from truecallerpy import login, get_installation_id
        phone = input("Phone number with country code (+91...): ").strip()
        login(phone)
        print("\nInstallation ID:\n")
        print(get_installation_id())
        return
    except ImportError:
        pass
    except Exception as e:
        print(f"API login failed: {e}")
        print("Falling back to CLI...")

    # CLI fallback
    if not shutil.which("truecallerpy"):
        print("truecallerpy not installed. Run: pip install truecallerpy")
        sys.exit(1)

    subprocess.run(["truecallerpy", "login"], check=False)
    result = subprocess.run(["truecallerpy", "-i"], capture_output=True, text=True)
    output = result.stdout.strip()
    if not output:
        print("No installation ID returned.")
        sys.exit(1)

    print("\nInstallation ID:\n")
    print(output)


if __name__ == "__main__":
    main()
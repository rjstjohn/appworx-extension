from setuptools import find_packages, setup

setup(
    name="appworx_extension",
    version="0.0.1",
    description="Dynatrace Extension 2.0 — AppWorx",
    author="Rick St John",
    packages=find_packages(),
    python_requires=">=3.10",
    install_requires=[
        # dt-extensions-sdk is provided by the EEC runtime on the ActiveGate.
        # Do not list it here or pip will try to bundle it into lib/ and
        # collide with what EEC supplies.
        "requests>=2.31.0",
    ],
)

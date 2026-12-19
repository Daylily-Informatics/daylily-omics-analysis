from setuptools import setup, find_packages

setup(
    name="daylily-omics-analysis",
    packages=find_packages(),
    python_requires=">=3.11",
    entry_points={
        "console_scripts": [
            "dayoa=daylily_omics_analysis.cli:main",
        ],
    },
    install_requires=[
        "pygraphviz",
        "PyYAML",
    ],
    package_data={
        "": ["scripts/*.sh"],  # Include all `.sh` files under the `scripts/` directory
        "daylily_omics_analysis": ["data/*.json"],
    },
)

#!/usr/bin/env bash

################################################################################
# Script Name: day_env_installer.sh
# Description: Sets up Miniconda and installs the DAYOA conda environment.
# Usage:       source ./day_env_installer.sh DAYOA
#              Provide 'DAYOA' as the argument to start the installation.
#              If the 'DAYOA' environment already exists, the script will prompt accordingly.
################################################################################


# Function to display usage information
usage() {
    echo "Usage: source $0 DAYOA"
    echo "This script installs Miniconda and sets up the DAYOA conda environment."
    echo "Provide 'DAYOA' as the argument to start the installation."
    return 2
}

# Check if the correct argument is provided
DY_ENVNAME="DAYOA"
SCRIPT_DIR=config/day/
DAYOA_ENV_CONTRACT="$SCRIPT_DIR/day_env_contract.sh"
if [[ ! -f "$DAYOA_ENV_CONTRACT" ]]; then
    echo "DAYOA environment contract is missing: $DAYOA_ENV_CONTRACT" >&2
    return 3
fi
source "$DAYOA_ENV_CONTRACT" || {
    echo "Failed to load DAYOA environment contract: $DAYOA_ENV_CONTRACT" >&2
    return 3
}
if [[ "$1" != "$DY_ENVNAME" ]]; then
    echo "Hello! This is the __ $DY_ENVNAME __ installation script."
    echo ""
    echo "The DAYOA environment installs the software needed to trigger Snakemake and run the Day (dy-) CLI."
    echo "To run and start the install, provide 'DAYOA' as the argument."
    echo ""
    echo "Usage: $0 DAYOA"
    echo ""
    echo "If you have an existing DAYOA install, you may need to remove it first:"
    echo "  conda env remove -n DAYOA"
    echo ""
    usage
fi

# Check if the shell is bash
if [[ "$SHELL" != "/bin/bash" ]]; then
    echo "Warning: This script is designed to work with bash."
    echo "Your current shell is $SHELL. Proceeding, but compatibility is not guaranteed."
    sleep 2
fi

echo "Path to environment working directory is $SCRIPT_DIR"

# Create .parallel directory if it doesn't exist
mkdir -p "$HOME/.parallel"

# Function to install Miniconda
install_miniconda() {
    echo "No conda environment detected."
    echo "Installing Miniconda to $CONDA_DIR"

    wget -q https://repo.anaconda.com/miniconda/Miniconda3-latest-Linux-x86_64.sh -O /tmp/Miniconda3.sh
    bash /tmp/Miniconda3.sh -b -p "$CONDA_DIR"
    rm /tmp/Miniconda3.sh

    source "$CONDA_DIR/etc/profile.d/conda.sh"
    conda init bash
    source "$HOME/.bashrc"
    conda activate

    echo "Conda installation complete."
    
}

# Detect or install conda
if command -v conda &> /dev/null; then
    CONDA_DIR="$(conda info --base)"
    if [[ -z "$CONDA_DIR" || ! -f "$CONDA_DIR/etc/profile.d/conda.sh" ]]; then
        echo "Error: conda is available but its base directory could not be resolved with 'conda info --base'." >&2
        return 3
    fi
    echo "Conda detected at $CONDA_DIR"
else
    CONDA_DIR="$HOME/miniconda3"
    install_miniconda
fi

# Ensure conda is initialized
source "$CONDA_DIR/etc/profile.d/conda.sh"

if conda env list | grep -q "^$DY_ENVNAME\s"; then
    echo "DAYOA environment already exists; no runtime rebuild will be performed."
    return 0
fi

install_mermaid_cli() {
    echo "Installing locked Mermaid CLI for the newly created DAYOA environment: $DAYOA_MERMAID_CLI_PACKAGE"
    conda activate "$DY_ENVNAME" || {
        echo "Failed to activate $DY_ENVNAME before Mermaid CLI installation."
        return 1
    }
    export PATH="$CONDA_PREFIX/bin:$PATH"
    if [[ -z "$CONDA_PREFIX" ]]; then
        echo "CONDA_PREFIX is not set after activating $DY_ENVNAME."
        return 1
    fi

    local mermaid_npm_source_dir mermaid_install_root mermaid_cli
    mermaid_npm_source_dir="$SCRIPT_DIR/npm/mermaid-cli"
    if [[ ! -s "$mermaid_npm_source_dir/package.json" ]] || [[ ! -s "$mermaid_npm_source_dir/package-lock.json" ]]; then
        echo "DAYOA Mermaid npm manifest or lockfile is missing from $mermaid_npm_source_dir."
        return 1
    fi
    mermaid_install_root="$CONDA_PREFIX/share/dayoa-mermaid-runtime"
    mkdir -p "$mermaid_install_root" || {
        echo "Failed to create DAYOA Mermaid npm install root: $mermaid_install_root"
        return 1
    }
    cp "$mermaid_npm_source_dir/package.json" "$mermaid_install_root/package.json" || {
        echo "Failed to stage the DAYOA Mermaid npm manifest."
        return 1
    }
    cp "$mermaid_npm_source_dir/package-lock.json" "$mermaid_install_root/package-lock.json" || {
        echo "Failed to stage the DAYOA Mermaid npm lockfile."
        return 1
    }
    PUPPETEER_SKIP_DOWNLOAD=true "$CONDA_PREFIX/bin/npm" ci --prefix "$mermaid_install_root" --omit=dev --no-audit --no-fund || {
        echo "Failed to install the locked DAYOA Mermaid npm runtime."
        return 1
    }
    mermaid_cli="$mermaid_install_root/node_modules/.bin/mmdc"
    if [[ ! -x "$mermaid_cli" ]]; then
        echo "Locked npm install did not create the Mermaid CLI at $mermaid_cli."
        return 1
    fi
    rm -f "$CONDA_PREFIX/bin/mmdc"
    ln -s "$mermaid_cli" "$CONDA_PREFIX/bin/mmdc" || {
        echo "Failed to expose the locked Mermaid CLI at $CONDA_PREFIX/bin/mmdc."
        return 1
    }

    local mermaid_browsers_cli
    mermaid_browsers_cli="$mermaid_install_root/node_modules/.bin/browsers"
    if [[ ! -x "$mermaid_browsers_cli" ]]; then
        echo "Locked npm install did not create the Puppeteer browsers CLI."
        return 1
    fi

    local mermaid_headless_shell
    mermaid_headless_shell="$(dayoa_mermaid_headless_shell_path)" || return 1
    echo "Installing declared Mermaid Chrome headless shell payload: $DAYOA_MERMAID_HEADLESS_SHELL_VERSION"
    PUPPETEER_SKIP_DOWNLOAD=true "$mermaid_browsers_cli" install "chrome-headless-shell@$DAYOA_MERMAID_HEADLESS_SHELL_VERSION" --path "$HOME/.cache/puppeteer" || {
        echo "Failed to install chrome-headless-shell@$DAYOA_MERMAID_HEADLESS_SHELL_VERSION."
        return 1
    }
    export PUPPETEER_EXECUTABLE_PATH="$mermaid_headless_shell"
    echo "DAYOA Mermaid runtime installed from the declared environment contract."
}

#conda install -y conda=25.5.1

# Update Conda Config
conda config --add channels conda-forge
conda config --add channels bioconda

conda config --set channel_priority strict || echo 'Failed to set conda priority to strict'
conda config --set repodata_threads 10 || echo 'Failed to set repodata_threads'
conda config --set verify_threads 4 || echo 'Failed to set verify_threads'
conda config --set execute_threads 4 || echo 'Failed to set execute_threads'
conda config --set always_yes yes || echo 'Failed to set always_yes'
conda config --set default_threads 10 || echo 'Failed to set default_threads'
conda tos accept --override-channels --channel https://repo.anaconda.com/pkgs/main
conda tos accept --override-channels --channel https://repo.anaconda.com/pkgs/r

# Create DAYOA only when it is absent. Existing environments returned above
# without re-entering this installer or probing Mermaid/Chrome runtime state.
conda install -y -n base -c conda-forge yq || echo 'Failed to install yq'
echo "Installing DAYOA environment..."
if conda env create -n "$DY_ENVNAME" -f "$SCRIPT_DIR/day.yaml"; then
    echo "DAYOA environment created successfully."
    install_mermaid_cli || return 1
    echo ""
    echo "Try the following commands to get started:"
    echo "  source dyoainit --cluster-budget-name <CLUSTER> --cost-center <COST_CENTER>"
    echo "  dy-a local"
    echo "  dy-r help"
else
    echo "Failed to create DAYOA environment."
    return 1
fi

echo ""
echo "Installation complete."
echo "Please log out and log back in, then run:"
echo "  source dyoainit --cluster-budget-name <CLUSTER> --cost-center <COST_CENTER>"
echo "  dy-a local"
echo "  dy-r help"

return 0

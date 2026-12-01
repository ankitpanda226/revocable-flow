#!/bin/bash
#SBATCH --job-name=revocableflow-campaign
#SBATCH --partition=gtx
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=4
#SBATCH --mem=24G
#SBATCH --time=00:15:00
#SBATCH --output=%x-%j.out

set -eo pipefail
set +u
: "${SLURM_JOB_ID:?Submit this script with sbatch}"
source /etc/profile
module purge
module load llm-r580-llamacpp/2026.10
set -u
cd "${SLURM_SUBMIT_DIR:?Missing submission directory}"
stage=${1:?Choose pilot or main}
case "$stage" in
    pilot|main) ;;
    *) exit 2 ;;
esac
export OMP_NUM_THREADS="$SLURM_CPUS_PER_TASK"
export PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH="$PWD/src"
sha256sum --quiet -c SHA256SUMS
module list
python --version
srun --ntasks=1 --gres=gpu:1 python -u -m revocable_flow.cook_campaign "$stage" --execute-cook

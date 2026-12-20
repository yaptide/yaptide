#!/bin/bash

./yaptide/admin/simulators.py download-shieldhit --dir /simulators/shieldhit12a/bin --decrypt

if [ -z "$S3_TOPAS_BUCKET" ] || [ -z "$S3_TOPAS_KEY" ] || [ -z "$S3_TOPAS_VERSION" ] || [ -z "$S3_GEANT4_BUCKET" ]; then
        echo "One or more environment variables required by TOPAS are not set, skipping TOPAS installation"
    else
        apt-get update

        apt-get install -y --no-install-recommends \
        libexpat1-dev \
        libgl1-mesa-dev \
        libglu1-mesa-dev \
        libxt-dev \
        xorg-dev \
        build-essential \
        libharfbuzz-dev \
        gfortran

        rm -rf /var/lib/apt/lists/*

        ./yaptide/admin/simulators.py download-topas --dir /simulators
fi


if [ -z "$S3_FLUKA_BUCKET" ] || [ -z "$S3_FLUKA_KEY" ]; then
    echo "One or more environment variables required by FLUKA are not set, skipping FLUKA installation"
else
    ./yaptide/admin/simulators.py download-fluka --dir /simulators
fi

# simulations running before a restart are lost (the engine marks them failed), so their directories can go
rm -rf "${TMPDIR:-/tmp}"/yaptide_task_*
# Ray's logs of the run before (e.g. the crash that restarted the container) stay, older ones go (named by time)
find /tmp/ray -maxdepth 1 -type d -name 'session_2*' 2>/dev/null | sort | head -n -1 | xargs -r rm -rf

# nproc ignores the container's CPU limit (MAX_CORES), so the limit comes first
NUM_CPUS="${RAY_NUM_CPUS:-$MAX_CORES}"
NUM_CPUS="${NUM_CPUS%.*}"
NUM_CPUS="${NUM_CPUS:-$(nproc)}"
if [ "$NUM_CPUS" -lt 1 ]; then
    NUM_CPUS=1
fi

# Ray's ports are open to every container of the project, so it always runs with a token (RAY_AUTH_MODE=token
# from compose): the one from .env, or one generated into ~/.ray/auth_token, read also by the healthcheck
if [ -z "$RAY_AUTH_TOKEN" ]; then
    ray get-auth-token --generate > /dev/null
fi

# an idle Ray worker process costs CPU all the time (it wakes 100 times a second), so after 5 minutes without a
# task all but one are stopped; a later simulation starts the others again (.env may set other values)
export RAY_num_workers_soft_limit="${RAY_num_workers_soft_limit:-1}"
export RAY_idle_worker_killing_time_threshold_ms="${RAY_idle_worker_killing_time_threshold_ms:-300000}"
# the log monitor, which hands the tasks' output to the engine's log, looks for new log files every 5 s instead
# of 10 times a second; a new file is still read from its start
export RAY_LOG_MONITOR_MANY_FILES_THRESHOLD=0 LOG_NAME_UPDATE_INTERVAL_S=5
# Ray's own logs (mostly its periodic state dumps, about 100 MB a day while idle) grow in the container until they
# rotate, by default at 512 MB per file with 5 backups; 50 MB with 2 backups bounds them (.env may set other values)
export RAY_ROTATION_MAX_BYTES="${RAY_ROTATION_MAX_BYTES:-$((50 * 1024 * 1024))}"
export RAY_ROTATION_BACKUP_COUNT="${RAY_ROTATION_BACKUP_COUNT:-2}"

# Ray runs in the background, the engine in the foreground: when the engine stops, the container restarts
# with everything that ran on it
# the object store holds only each simulation's input (tens to hundreds of kB) and task results too large to return
# inline (logfiles of failed tasks); the results go through storage, so 512 MB is plenty (Ray's minimum is 75 MB).
# The store lives in /dev/shm, which Docker limits to 64 MB per container unless set otherwise: docker-compose.yml
# gives this service shm_size: 1gb. The store must stay below that limit; Ray puts a store /dev/shm cannot hold
# under /tmp on disk instead, which is much slower. A larger store needs a larger shm_size too.
ray start --head --port=6379 --num-cpus="$NUM_CPUS" --object-store-memory=$((512 * 1024 * 1024)) \
    --include-dashboard=false --disable-usage-stats
# imported, not run as __main__: Ray would then send the engine's actors by value, with the database object in them
exec python -c "from yaptide.engine.engine import main; main()"

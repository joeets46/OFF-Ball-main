#!/usr/bin/env bash
# Start one HDFS service: start-hdfs.sh namenode | datanode
#
# Used instead of the image's own entrypoint, because bde2020/hadoop-* and
# apache/hadoop read their settings from differently named variables. This way
# the same two XML files configure either image.
set -euo pipefail

role="$1"
home="${HADOOP_HOME:-/opt/hadoop}"
export HADOOP_CONF_DIR="${HADOOP_CONF_DIR:-$home/etc/hadoop}"
cp /lake-conf/*.xml "$HADOOP_CONF_DIR/"

# Format only a volume that has never held a filesystem.
if [ "$role" = namenode ] && [ ! -f /hadoop/dfs/name/current/VERSION ]; then
    "$home/bin/hdfs" namenode -format -nonInteractive
fi

exec "$home/bin/hdfs" "$role"

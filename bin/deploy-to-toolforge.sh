#!/bin/bash
user=""
if [ -n "$1" ]; then
    user="$1"
    shift
fi

ansible-playbook -i deploy/hosts deploy/main.yml -u $user --diff "$@"

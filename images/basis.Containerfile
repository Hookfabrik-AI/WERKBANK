# werkbank-basis:f44 – Grundwerkzeuge für Läufe (Python, pytest, git, C-Werkzeuge)
FROM registry.fedoraproject.org/fedora:44
RUN dnf -y install --setopt=install_weak_deps=False \
        python3 python3-pytest git-core make gcc diffutils findutils \
    && dnf clean all

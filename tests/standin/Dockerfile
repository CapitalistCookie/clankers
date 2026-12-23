# A stand-in for the work machine or for a device (tests/standin/walk.py)
FROM debian:trixie
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends openssh-server python3 bubblewrap sshfs fuse3 \
    tmux curl git procps ripgrep ca-certificates locales-all >/dev/null && mkdir -p /run/sshd
RUN useradd -m -u 1000 -s /bin/bash user && mkdir -p /home/user/.ssh /ssd /data /srv && chown user /ssd /data /srv
COPY key.pub /home/user/.ssh/authorized_keys
RUN chown -R user:user /home/user/.ssh && chmod 700 /home/user/.ssh && chmod 600 /home/user/.ssh/authorized_keys
CMD ["/usr/sbin/sshd","-D","-e"]

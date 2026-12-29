class Keel < Formula
  desc "Zero-dependency multi-asset investment research, valuation, and portfolio risk terminal"
  homepage "https://github.com/0xSynapse/keel"
  # Publish a release tarball via `./scripts/package-release.sh`, upload to GitHub Releases,
  # then replace `sha256` below for public Homebrew tap installs.
  url "https://github.com/0xSynapse/keel/releases/download/v2.0.0/keel-2.0.0.tar.gz"
  sha256 "5dcd4f4c3949437db11038501ec9317294392247bd7e5e39726786423f0c365a"
  version "2.0.0"
  license "MIT"

  depends_on "python@3.13"

  def install
    pycache = Dir["monitor/**/__pycache__"]
    rm_r(pycache) unless pycache.empty?

    libexec.install "monitor/cli.py", "monitor/fetch.py", "monitor/engine"
    pkgshare.install "monitor/config.yaml", "monitor/assets", "monitor/FRAMEWORK.md", "monitor/RUNBOOK.md"

    (bin/"keel").write <<~EOS
      #!/usr/bin/env bash
      set -euo pipefail
      export KEEL_SHARE_DIR="${KEEL_SHARE_DIR:-#{pkgshare}}"
      for d in "#{HOMEBREW_PREFIX}/opt/libpq/bin" "#{HOMEBREW_PREFIX}"/opt/postgresql@*/bin; do
        if [ -d "$d" ]; then
          export PATH="$d:$PATH"
        fi
      done
      exec "#{Formula["python@3.13"].opt_bin}/python3.13" "#{libexec}/cli.py" "$@"
    EOS
    chmod 0755, bin/"keel"
  end

  def caveats
    <<~EOS
      Keel stores positions, trades, theses, and macro history only in PostgreSQL.
      Start your local PostgreSQL service (e.g. postgresql@14 or postgresql@17) or set KEEL_DATABASE_URL:
        brew services start postgresql@17   # or postgresql@14 if already installed
        createdb keel
        keel db init

      On first run, keel initializes ~/.config/keel/ from seed profiles in:
        #{pkgshare}

      To point Homebrew-installed `keel` at an existing checkout directory instead:
        export KEEL_HOME="/path/to/keel/monitor"
    EOS
  end

  test do
    assert_match "keel #{version}", shell_output("#{bin}/keel --version")
    ENV["KEEL_HOME"] = testpath.to_s
    out = shell_output("#{bin}/keel list")
    assert_match "strk", out
    daay = shell_output(
      "#{bin}/keel calc daay strk --fdv 400000000 --annual-fees 2000000 --take-rate 0.5 --annual-emissions 20000000 --json",
    )
    assert_match "Net Dilutive", daay
  end
end

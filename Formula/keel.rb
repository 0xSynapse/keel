class Keel < Formula
  desc "Multi-asset investment research, multi-currency ledger, valuation, and portfolio risk terminal"
  homepage "https://github.com/0xSynapse/keel"
  # Publish a release tarball via `./scripts/package-release.sh`, upload to GitHub Releases,
  # then replace `sha256` below for public Homebrew tap installs.
  url "https://github.com/0xSynapse/keel/releases/download/v3.3.0/keel-3.3.0.tar.gz"
  sha256 "e756196f70c8a7439a479a568eca53db532b1b662b9643a99c63af887d3ee401"
  version "3.3.0"
  license "MIT"

  depends_on "python@3.13"

  def install
    pycache = Dir["monitor/**/__pycache__"]
    rm_r(pycache) unless pycache.empty?

    libexec.install "monitor/cli.py", "monitor/fetch.py", "monitor/engine", "monitor/service", "monitor/server", "monitor/evals"
    pkgshare.install "monitor/config.yaml", "monitor/assets", "monitor/FRAMEWORK.md", "monitor/RUNBOOK.md", "skills"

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
        keel db migrate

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

    ENV["KEEL_DATABASE_URL"] = "postgresql:///keel_definitely_missing_formula"
    db_out = shell_output("#{bin}/keel db status 2>&1", 1)
    assert_match "Error:", db_out
    refute_match "Traceback", db_out

    skills_out = shell_output("#{bin}/keel skills list --json")
    assert_match "keel-research", skills_out
    assert_match "keel-portfolio", skills_out
  end
end

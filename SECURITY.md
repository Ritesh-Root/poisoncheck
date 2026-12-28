# Security

PoisonCheck opens files that someone may have built to attack it.

**A hidden text that gets past the check** is a missed trick. Open an issue with the smallest file that shows it, and use invented text.

**A file that does more than that**, such as running code, reading other files or writing outside the output file, should stay private. Use "Report a vulnerability" on the Security tab of this repository.

Each file is read in its own process with a three-minute limit. Memory is not limited, and the process is not sandboxed. Don't offer PoisonCheck as a public upload service without adding both.

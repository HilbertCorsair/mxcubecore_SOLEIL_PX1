"""The proposals allowed to log in on PROXIMA1, kept in the local Redis server.

A proposal is enabled for 24 h from its activation date and time. Used by
SOLEILSession at login and by the Proposal Registry of the staff in the web
interface. Also runs on its own, on the machine of the Redis server:

    python -m mxcubecore.scripts.proposal_db cli
    python -m mxcubecore.scripts.proposal_db check 20100025
"""

import argparse
import cmd
import datetime
import re
from typing import Dict, List

import redis

# Redis configuration
REDIS_HOST = "localhost"
REDIS_PORT = 6379
REDIS_DB = 0
REDIS_PREFIX = "proposal:"  # Key prefix for Redis

ENABLED_FOR = 24 * 60 * 60  # seconds from the activation


class ProposalDatabase:
    def __init__(self, host=REDIS_HOST, port=REDIS_PORT, db=REDIS_DB):
        """Initialize the connection to Redis."""
        self.redis_client = redis.Redis(host=host, port=port, db=db, decode_responses=True)

    def enable_proposal(self, proposal_number: str, date: str, time: str) -> None:
        """
        Adds a proposal to the Redis database.

        Args:
            proposal_number: 8-digit project number
            date: Date in DD/MM/YYYY format
            time: Time in HH:MM format

        Raises:
            ValueError: a value is not valid, the message says which
            redis.RedisError: the database cannot be written
        """
        if not self._validate_proposal_number(proposal_number):
            raise ValueError("Proposal number must contain exactly 8 digits.")

        if not self._validate_date(date):
            raise ValueError("Date must be a valid date in DD/MM/YYYY format.")

        if not self._validate_time(time):
            raise ValueError("Time must be a valid time in HH:MM format.")

        activation_timestamp = datetime.datetime.strptime(
            f"{date} {time}", "%d/%m/%Y %H:%M"
        ).timestamp()

        # A unique key for this proposal activation
        proposal_key = f"{REDIS_PREFIX}{proposal_number}:{activation_timestamp}"

        self.redis_client.hset(
            proposal_key,
            mapping={
                "proposal_number": proposal_number,
                "activation_date": date,
                "activation_time": time,
                "activation_timestamp": activation_timestamp,
                "created_at": datetime.datetime.now().isoformat(),
            },
        )

        # Also maintain a set of all keys for this proposal number for easier lookup
        self.redis_client.sadd(f"{REDIS_PREFIX}{proposal_number}:keys", proposal_key)

    def list_proposals(self) -> List[Dict[str, str]]:
        """
        All the activations in the database, the latest activation first.

        Returns:
            list: proposal_number, date, time and status ("active", "upcoming"
            or "expired") of each activation
        """
        pipeline = self.redis_client.pipeline()
        for keys in self.redis_client.scan_iter(f"{REDIS_PREFIX}*:keys"):
            for key in self.redis_client.smembers(keys):
                pipeline.hgetall(key)
        activations = [data for data in pipeline.execute() if data]
        activations.sort(
            key=lambda data: float(data["activation_timestamp"]), reverse=True
        )

        return [
            {
                "proposal_number": data["proposal_number"],
                "date": data["activation_date"],
                "time": data["activation_time"],
                "status": self._status(float(data["activation_timestamp"])),
            }
            for data in activations
        ]

    def is_proposal_enabled(self, proposal_number: str) -> bool:
        """
        Checks if a project is currently enabled.

        A project is considered enabled if:
        1. It exists in the database
        2. The current time is greater than the activation date/time
        3. The current time is less than the activation date/time + 24h

        Args:
            proposal_number: Project number to check

        Returns:
            bool: True if the project is enabled, False otherwise
        """
        if not self._validate_proposal_number(proposal_number):
            return False

        try:
            # Get all keys for this proposal
            proposal_keys = self.redis_client.smembers(f"{REDIS_PREFIX}{proposal_number}:keys")

            # If no proposals found
            if not proposal_keys:
                return False

            # Check each proposal
            for key in proposal_keys:
                proposal_data = self.redis_client.hgetall(key)

                if not proposal_data:
                    continue

                activation = float(proposal_data.get("activation_timestamp", 0))
                if self._status(activation) == "active":
                    return True

            return False

        except Exception as e:
            print(f"Error checking the proposal: {e}")
            return False

    @staticmethod
    def _status(activation_timestamp: float) -> str:
        """Where the current time is in the 24 h of an activation."""
        now = datetime.datetime.now().timestamp()
        if now < activation_timestamp:
            return "upcoming"
        if now <= activation_timestamp + ENABLED_FOR:
            return "active"
        return "expired"

    def _validate_proposal_number(self, proposal_number: str) -> bool:
        """Validates that the proposal number contains exactly 8 digits."""
        return bool(re.fullmatch(r"[0-9]{8}", proposal_number))

    def _validate_date(self, date: str) -> bool:
        """Validates that the date is in DD/MM/YYYY format and represents a valid date."""
        try:
            if not re.fullmatch(r"[0-9]{2}/[0-9]{2}/[0-9]{4}", date):
                return False

            day, month, year = map(int, date.split("/"))
            datetime.datetime(year, month, day)
            return True
        except ValueError:
            return False

    def _validate_time(self, time: str) -> bool:
        """Validates that the time is in HH:MM format and represents a valid time."""
        try:
            if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", time):
                return False

            hour, minute = map(int, time.split(":"))
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                return False

            return True
        except ValueError:
            return False


class ProposalCLI(cmd.Cmd):
    """Command-line interface for managing proposals."""

    intro = "Welcome to the proposal manager. Type 'help' to see available commands.\n"
    prompt = "(proposals) "

    def __init__(self):
        super().__init__()
        self.db = ProposalDatabase()

    def do_enable(self, arg):
        """Enable a proposal: enable"""
        proposal_number = input("Enabled proposal (8 digits): ")
        date = input("Date (DD/MM/YYYY): ")
        time = input("Time (HH:MM): ")

        try:
            self.db.enable_proposal(proposal_number, date, time)
        except (ValueError, redis.RedisError) as e:
            print(f"Failed to activate the proposal: {e}")
        else:
            print(
                f"Proposal {proposal_number} successfully activated "
                f"for {date} at {time}."
            )

    def do_check(self, arg):
        """Check if a proposal is enabled: check <proposal_number>"""
        args = arg.split()
        if len(args) != 1:
            print("Usage: check <proposal_number>")
            return

        proposal_number = args[0]
        result = self.db.is_proposal_enabled(proposal_number)
        print(f"Proposal {proposal_number} is {'enabled' if result else 'disabled'}.")

    def do_exit(self, arg):
        """Exit the program: exit"""
        print("Goodbye!")
        return True

    def do_quit(self, arg):
        """Exit the program: quit"""
        return self.do_exit(arg)


def is_proposal_enabled(proposal_number: str) -> bool:
    """
    Utility function to check if a proposal is enabled.

    Args:
        proposal_number: Proposal number to check

    Returns:
        bool: True if the proposal is enabled, False otherwise
    """
    db = ProposalDatabase()
    return db.is_proposal_enabled(proposal_number)


def main():
    """Main entry point of the program."""
    parser = argparse.ArgumentParser(description="Proposal Manager")

    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # Command to start the CLI interface
    cli_parser = subparsers.add_parser("cli", help="Start the command-line interface")

    # Command to directly check a proposal
    check_parser = subparsers.add_parser("check", help="Check if a proposal is enabled")
    check_parser.add_argument("proposal", help="Proposal number to check")

    args = parser.parse_args()

    if args.command == "cli":
        ProposalCLI().cmdloop()
    elif args.command == "check":
        result = is_proposal_enabled(args.proposal)
        print(result)
    else:
        # Start the CLI interface by default
        ProposalCLI().cmdloop()


if __name__ == "__main__":
    main()

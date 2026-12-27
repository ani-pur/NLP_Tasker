# THIS MODULE HANDLES CREDENTIALS AND AUTHENTICATION


import werkzeug.security as wz
import hashlib
import os
import secrets
from functools import cache
import psycopg2

if __name__ != "__main__":      # the menu at the bottom (run from the CLI) only needs dbConnect()
    from logic.tasks_db import get_db_connection

# A new connection of its own, for the CLI menu and the sync worker's lock (logic/ics_sync.py).
# Web requests use the shared pool instead: opening a connection takes far longer than the query.
def dbConnect():
    return psycopg2.connect(
        dbname = os.environ.get('POSTGRES_DB'),
        user = os.environ.get('POSTGRES_USER'),
        password = os.environ.get('POSTGRES_PASSWORD'),
        host = os.environ.get('POSTGRES_HOST'),
        port = os.environ.get('POSTGRES_PORT')
    )



# create profile
def hasher():     
    
    name = str(input("enter name: "))
    password = str(input("enter password: "))
    hashedPass = wz.generate_password_hash(password)
    
    with dbConnect() as conn:
        with conn.cursor() as cur:
            try: 
                cur.execute(
                    "INSERT INTO users VALUES (%s, %s)",(name,hashedPass)
                )
                conn.commit()

            except psycopg2.Error as e:
                print("DB error: ",e)

    return hashedPass

def hash_password(password: str):
    return wz.generate_password_hash(password)


# PASSWORD RESET FUNCTIONS

def get_user_by_email(email):
    """Returns (username, email on file) if a user with this email exists, else None. Upper and lower case
    don't matter (phones like to capitalize the first letter); an exact match goes first."""
    with get_db_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT username, email FROM users WHERE lower(email) = lower(%s) "
                    "ORDER BY email = %s DESC LIMIT 1;", (email, email))
        return cur.fetchone()

def _token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()

def generate_reset_token(username):
    """Generates a secure token and returns it. Only its hash is stored in password_reset_tokens, so nobody
    who sees the table (or a backup) can use it."""
    token = secrets.token_urlsafe(32)
    with get_db_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO password_reset_tokens (token, username) VALUES (%s, %s);",
            (_token_hash(token), username)
        )
        conn.commit()
    return token

def verify_reset_token(token):
    """Checks token is valid, unused, and within 15-min window, and marks it as used, in one statement.
    Returns username if valid, None otherwise."""
    with get_db_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE password_reset_tokens SET used = TRUE "
            "WHERE token = %s AND used = FALSE AND created_at > NOW() - INTERVAL '15 minutes' "
            "RETURNING username;",
            (_token_hash(token),)
        )
        row = cur.fetchone()
        conn.commit()
    return row[0] if row else None

def update_password(username, new_password):
    """Hashes and updates the password for a given user, and voids any other reset links they have.
    Every login made with the old password ends too (see logic/security.py)."""
    new_hash = wz.generate_password_hash(new_password)
    with get_db_connection() as conn, conn.cursor() as cur:
        cur.execute("UPDATE users SET pwhash = %s WHERE username = %s;", (new_hash, username))
        cur.execute("UPDATE password_reset_tokens SET used = TRUE WHERE username = %s AND NOT used;", (username,))
        conn.commit()

def delProfile():

    with dbConnect() as conn:
        with conn.cursor() as cur:
            try:
                
                cur.execute("SELECT * FROM users;")
                rows = cur.fetchall()
                for i in rows: 
                    print('\n',i,'\n')
                
                name = str(input("enter name of profile to delete: "))

                cur.execute(
                    "DELETE FROM users WHERE USERNAME = %s ;"
                ,(name,))

                conn.commit()

                cur.execute("SELECT * FROM users;")
                rows = cur.fetchall()
                for i in rows: 
                    print('\n',i,'\n')

            except psycopg2.Error as e:
                print("DB error: ",e)

def _approve(cur, pending_id=None):
    """Move one pending profile (or, without an id, every one) into users. Returns the usernames moved.
    Ones that can't be moved stay pending: the username is taken, or something is too long for users."""
    cur.execute(
        "WITH moved AS ("
        "INSERT INTO users (username, pwhash, email) "
        "SELECT username, password_hash, email FROM pendingapprovals "
        "WHERE (%(id)s IS NULL OR id = %(id)s) AND length(username) <= 30 AND length(coalesce(email, '')) <= 80 "
        "ON CONFLICT (username) DO NOTHING RETURNING username) "
        "DELETE FROM pendingapprovals p USING moved WHERE p.username = moved.username RETURNING p.username",
        {"id": pending_id})
    return [r[0] for r in cur.fetchall()]

# approve pending profiles
def merge_approve():
    print("\n Options: \n \t 1: List pending profiles \n \t 2: Approve and merge manually \n \t 3: Approve and merge all \n \t 4. Exit \n")
    choice = int(input('1/2/3: '))

    # List pending profiles
    if choice == 1:
        with dbConnect() as conn:
            with conn.cursor() as cur:
                try:
                    cur.execute("SELECT * FROM PendingApprovals;")
                    dbResponse = cur.fetchall()
                    for i in dbResponse:
                        print('\n',i,'\n')
                except psycopg2.Error as e:
                    print("DB error: ",e)
        merge_approve()
    
    # Approve and merge manually, iterate through rows
    elif choice == 2:
        with dbConnect() as conn:
            with conn.cursor() as cur:
                try:
                    cur.execute("SELECT * FROM PendingApprovals;")
                    dbResponse = cur.fetchall()
                    for i in dbResponse:
                        print('\n',i,'\n')
                        choice_2 = str(input('Approve? y/n: '))
                        if choice_2 == 'y':
                            index=i[0]  # index of row
                            merged = _approve(cur, index)
                            conn.commit()
                            print(f'Merged {index}' if merged else f'[!] {index} NOT merged: username taken, or name/email too long')
                        elif choice_2 == 'n':
                            index=i[0]
                            cur.execute(f"DELETE FROM pendingapprovals WHERE id = {index};")
                            print(f"Deleted {index}")
                            conn.commit()
                        else:
                            print("[!] y: yes \t n: no")
                except psycopg2.Error as e:
                    print("DB error: ",e)

    # Approve and merge all
    elif choice == 3:
        print("[!] MERGE ALL [!] \n Are you sure? \n y/n: ")
        confirmation = str(input())
        if confirmation == 'y':
            with dbConnect() as conn:
                with conn.cursor() as cur:
                    try:
                        print('\n MERGING INTO TABLE [USERS] \n')
                        merged = _approve(cur)
                        conn.commit()
                        print('\n Merged:', ', '.join(merged) or 'none', '\n')
                        cur.execute("SELECT username FROM pendingapprovals ORDER BY id;")
                        left = [r[0] for r in cur.fetchall()]
                        if left:
                            print(' [!] Still pending (username taken, or name/email too long):', ', '.join(left), '\n')

                    except psycopg2.Error as e:
                        print("DB error: ", e)
        elif confirmation == 'n':
            merge_approve()

    # Exit to previous menu        
    elif choice == 4: 
        return None
    
    # Trash input default case
    else: 
        merge_approve()



def displayProfiles():
    with dbConnect() as conn:
        with conn.cursor() as cur:
            try:
                cur.execute("SELECT * FROM users;")
                dbResponse = cur.fetchall()
                for i in dbResponse:
                    print('\n',i, '\n')
            except psycopg2.Error as e:
                print("DB error: ",e)


@cache
def _nobodys_hash():
    return wz.generate_password_hash(secrets.token_hex())

# AUTHENTICATE LOGIN
def verify_login(username, input_pass):
    with get_db_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT username, pwhash FROM users WHERE username = %s;",
            (username,)
        )
        row = cur.fetchone()

    # checked after the connection is back in the pool: the hashing is slow on purpose
    if row is None or not row[1]:
        # user doesn't exist: take just as long, so the response time doesn't give away which names do
        wz.check_password_hash(_nobodys_hash(), input_pass)
        return None

    if wz.check_password_hash(row[1], input_pass):
        return row[0]  # username

    return None


# menu for CRUD operations
def crudOps():
    while True:
        menuInp = int(input(" 1. create profile \n 2. delete profile \n 3. display profiles \n 4. Approve accounts \n 5. exit \n"))
        if menuInp==1:
            hasher()

        elif menuInp==2:
            delProfile()
        
        elif menuInp==3:
            displayProfiles()
        
        elif menuInp==4:
            merge_approve()
        
        elif menuInp==5:
            break
        



# if program is run from CLI
if __name__=="__main__":
    crudOps()



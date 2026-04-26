from flask import Flask, request, jsonify,Response
from pymongo import MongoClient
from bson.json_util import dumps
import json
import re
from typing import Dict, Any, List
from flask_cors import CORS
import os
import requests
import jwt
from flask_pymongo import PyMongo
from bson.objectid import ObjectId
from gridfs import GridFS
from functools import wraps
import random
from datetime import datetime, timedelta
from werkzeug.security import generate_password_hash, check_password_hash
import torch
import torch.nn as nn
import torch.nn.functional as F
from torchvision import models, transforms as T
from PIL import Image
import io
from dotenv import load_dotenv


load_dotenv()

# ================= CONFIG =================

MONGO_URI = os.getenv("MONGO_URI")
SECRET_KEY = os.getenv("SECRET_KEY", "medflora")
PLANTNET_API_KEY = os.getenv("PLANTNET_API_KEY")
PLANTNET_API_URL = "https://my-api.plantnet.org/v2/identify/all"

if not MONGO_URI or not PLANTNET_API_KEY:
    print("❌ ERROR: Missing required environment variables in .env file.")
    print("Ensure MONGO_URI and PLANTNET_API_KEY are defined.")
    exit(1) # Stops the script immediately


MONGO_DB_NAME = "Plants"
PLANT_COLLECTION_NAME = "medflora_final_data_v2"

MODEL_PATH = "best_model.pth"
SPECIES_NAMES_PATH = "plantnet300K_species_names.json"

DEVICE = "cuda" if torch.cuda.is_available() else "cpu"


# ================= FLASK =================

app = Flask(__name__)
CORS(app)

app.config["MONGO_URI"] = MONGO_URI
app.config["SECRET_KEY"] = SECRET_KEY

# ================= DATABASE =================

mongo = PyMongo(app)

db = mongo.cx[MONGO_DB_NAME]

plant_collection = db[PLANT_COLLECTION_NAME]

user_plant_collection = db["user_plants"]
prediction_history_collection = db["prediction_history"]
local_prediction_collection = db["local_prediction_history"]
final_verified_collection = db["final_verified_plants"]

fs = GridFS(db)

print("✅ MongoDB initialized")


# ================= MODEL =================

with open(SPECIES_NAMES_PATH, "r") as f:
    SPECIES_NAMES = json.load(f)

ALLOWED_SPECIES = {
    "1363227", "1392475", "1356022", "1364099", "1355937",
    "1359517", "1357330", "1358752", "1359620", "1363128",
    "1363991", "1355936", "1394460", "1363740", "1394994",
    "1364173", "1359616", "1364164", "1361823", "1361824",
    "1397364", "1358095", "1363130", "1389510", "1374048",
    "1367432", "1409238", "1397268", "1393614", "1356781",
    "1369887", "1393241", "1394420", "1398178", "1408774",
    "1435714", "1394591", "1385937", "1355932", "1358094",
    "1393425", "1393423", "1398592", "1408961", "1358133",
    "1358766", "1361656", "1384485", "1356257", "1358689",
    "1394382", "1359498", "1362490", "1357635", "1355990",
    "1363336", "1396824", "1400100", "1418146", "1356075",
    "1356382", "1360978", "1363764", "1394454", "1364159",
    "1393393", "1362294", "1409295", "1369960", "1359669",
    "1355978", "1391483", "1394404", "1398515", "1356111"
}

CLASSES = sorted(ALLOWED_SPECIES)
IDX_TO_CLASS = {i: c for i, c in enumerate(CLASSES)}
NUM_CLASSES = len(CLASSES)

val_tfms = T.Compose([
    T.Resize(400),
    T.CenterCrop(384),
    T.ToTensor(),
    T.Normalize([0.485,0.456,0.406],
                [0.229,0.224,0.225])
])


def load_local_model():
    model = models.swin_b(weights=None)
    model.head = nn.Linear(model.head.in_features, NUM_CLASSES)

    state_dict = torch.load(MODEL_PATH, map_location=DEVICE)
    model.load_state_dict(state_dict)

    model.to(DEVICE)
    model.eval()

    print("✅ Local Swin model loaded")
    return model

local_model = load_local_model()



# ================= UTILITIES =================

# Helper function to parse data and handle MongoDB's ObjectId
def jsonify_mongo_data(data):
    """Converts MongoDB document(s) to JSON string and parses back to Python object."""
    if data is None:
        return None
    # dumps handles ObjectId and other BSON types automatically
    return json.loads(dumps(data))


# Helper function to clean the name for database lookup
def clean_name_for_db_lookup(name):
    """Strips leading/trailing whitespace and trailing punctuation like periods."""
    name = name.strip()
    name = re.sub(r'[.,;:]+$', '', name).strip()
    return name


def save_image_from_url_to_gridfs(url):
    try:
        r = requests.get(url)
        r.raise_for_status()

        file_id = fs.put(
            r.content,
            filename="prediction.jpg",
            content_type="image/jpeg"
        )

        return file_id

    except Exception as e:
        print("GridFS save error:", e)
        return None

# ================= AUTH =================


def token_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        token = None
        # Extract token from 'Authorization: Bearer <token>'
        if 'Authorization' in request.headers:
            auth_header = request.headers['Authorization']
            try:
                token = auth_header.split(" ")[1]
            except IndexError:
                return jsonify({'msg': 'Token is missing!'}), 401

        if not token:
            return jsonify({'msg': 'Token is missing!'}), 401

        try:
            # Decode the token
            data = jwt.decode(token, app.config['SECRET_KEY'], algorithms=["HS256"])
            # In your login, 'sub' is the string user_id
            current_user_id = data['sub']
        except Exception as e:
            return jsonify({'msg': 'Token is invalid!', 'error': str(e)}), 401

        return f(current_user_id, *args, **kwargs)

    return decorated

def get_user_id_from_token():
    auth_header = request.headers.get("Authorization")
    print("Auth header:", auth_header)

    if not auth_header:
        print("No auth header")
        return None

    try:
        token = auth_header.split(" ")[1]

        decoded = jwt.decode(
            token,
            app.config["SECRET_KEY"],
            algorithms=["HS256"]
        )

        print("Decoded JWT:", decoded)

        return decoded["sub"]

    except Exception as e:
        print("JWT decode error:", e)
        return None


@app.route('/signup', methods=['POST'])
def signup():
    data = request.get_json()

    email = data.get('email')
    password = data.get('password')
    phone = data.get('phone')
    role = data.get('role', 'user') # Get the role from the request, default to 'user'

    if not email or not password or not phone:
        return jsonify({"msg": "Email, password and phone are required"}), 400

    # ... (Keep your OTP check and existing user check logic) ...

    hashed_pw = generate_password_hash(password)

    db.users.insert_one({
        "email": email,
        "password": hashed_pw,
        "phone": phone,
        "role": role, # ✅ Now dynamic based on the Flutter choice
        "is_profile_complete": False if role == 'curator' else True 
    })

    return jsonify({"msg": "User created"}), 201



@app.route('/login', methods=['POST'])
def login():
    data = request.get_json()
    user = db.users.find_one({"email": data['email']})

    if user and check_password_hash(user['password'], data['password']):
        user_id = str(user['_id'])
        role = user.get('role', 'user')
        
        # This logic tells Flutter if the curator has finished their setup
        # is_complete = user.get('is_profile_complete', False) if role == 'curator' else True
        
        is_complete = user.get('is_profile_complete', False) if role in ['curator', 'senior_curator'] else True
        
        payload = {
            "sub": user_id,
            "email": user['email'],
            "role": role,
            "iat": datetime.utcnow(),
            "exp": datetime.utcnow() + timedelta(hours=24)
        }

        token = jwt.encode(payload, app.config["SECRET_KEY"], algorithm="HS256")

        return jsonify({
            "access_token": token,
            "role": role,
            "userId": user_id,
            "email": user['email'],
            "isProfileComplete": is_complete,
            # Fetch these fields so the Profile Page can show them
            "fullName": user.get('full_name', 'Not provided'),
            "phone": user.get('phone', 'Not provided'),
            "position": user.get('position', 'Staff'),
            "affiliation": user.get('affiliation', 'Independent')
        }), 200

    return jsonify({"msg": "Invalid credentials"}), 401



# --- SEND OTP ---
@app.route('/send-otp', methods=['POST'])
def send_otp():
    data = request.get_json()
    phone = data.get('phone')

    if not phone:
        return jsonify({"msg": "Phone number required"}), 400

    # Generate 6-digit OTP
    otp = str(random.randint(100000, 999999))

    expires_at = datetime.utcnow() + timedelta(minutes=5)

    # Remove old OTPs for this phone
    db.otp_verifications.delete_many({"phone": phone})

    # Store new OTP
    db.otp_verifications.insert_one({
        "phone": phone,
        "otp": otp,
        "expires_at": expires_at,
        "verified": False
    })

    # TEMP: print OTP (SMS will come later)
    print(f"OTP for {phone} is {otp}")

    return jsonify({"msg": "OTP generated"}), 200

# --- Verify otp ---
@app.route('/verify-otp', methods=['POST'])
def verify_otp():
    data = request.get_json()
    phone = data.get('phone')
    otp = data.get('otp')

    if not phone or not otp:
        return jsonify({"msg": "Phone and OTP required"}), 400

    record = db.otp_verifications.find_one({
        "phone": phone,
        "otp": otp
    })

    if not record:
        return jsonify({"msg": "Invalid OTP"}), 400

    if record['expires_at'] < datetime.utcnow():
        return jsonify({"msg": "OTP expired"}), 400

    db.otp_verifications.update_one(
        {"_id": record["_id"]},
        {"$set": {"verified": True}}
    )

    return jsonify({"msg": "OTP verified"}), 200


# ================= ROUTES =================



# --- API Endpoint 1: Search by Plant Name (FETCH ALL DETAILS) ---
@app.route('/search/plant/<plant_name>', methods=['GET'])
def search_by_plant_name(plant_name):
    """
    Retrieves all comprehensive data for a given botanical plant name,
    searching the 'name_scientific' field.
    """
    if plant_collection is None:
        return jsonify({'error': 'Database connection failed'}), 500

    clean_input_name = clean_name_for_db_lookup(plant_name)

    try:
        # 1. Primary match on the 'name_scientific' field (exact match after cleaning)
        query = {"name_scientific": clean_input_name}
        result = plant_collection.find_one(query)

        if result:
            # Reformat the result keys for cleaner API output structure
            output_data = jsonify_mongo_data(result)

            return jsonify({
                "status": "success",
                "query": plant_name,
                "data": output_data
            }), 200
        else:
            # 2. Fallback case-insensitive regex search
            case_insensitive_query = {
                "name_scientific": {"$regex": f"^{re.escape(clean_input_name)}$", "$options": "i"}
            }
            fallback_result = plant_collection.find_one(case_insensitive_query)

            if fallback_result:
                return jsonify({
                    "status": "success",
                    "query": plant_name,
                    "data": jsonify_mongo_data(fallback_result)
                }), 200
            else:
                return jsonify({'error': f'Plant "{plant_name}" not found in the database.'}), 404

    except Exception as e:
        print(f"Error searching by plant name: {e}")
        return jsonify({'error': 'An internal database error occurred.'}), 500



# --- API Endpoint 2: Search by State Name (FETCH PLANT LIST) ---
@app.route('/search/state/<state_name>', methods=['GET'])
def search_by_state_name(state_name):
    """
    Retrieves a list of all plant names available in the specified Indian state.
    Uses the efficient array query on the 'state_availability' field.
    """
    if plant_collection is None:
        return jsonify({'error': 'Database connection failed'}), 500

    # Input is converted to Title Case (matching the format used during import)
    clean_state = state_name.strip().title()

    try:
        # CRITICAL FIX: Direct array query {field: value} works because data is an array
        query = {
            "state_availability": clean_state
        }

        # We project only the names for the list
        projection = {"name_scientific": 1, "name_common": 1, "_id": 0}

        results = plant_collection.find(query, projection)

        plant_list_raw = jsonify_mongo_data(list(results))

        if plant_list_raw:
            # Rename fields in the output for app clarity
            plant_list = []
            for plant in plant_list_raw:
                plant_list.append({
                    'botanical_name': plant.get('name_scientific'),
                    'common_name': plant.get('name_common')
                })

            return jsonify({
                'status': 'success',
                'state': clean_state,
                'count': len(plant_list),
                'plants': plant_list
            }), 200
        else:
            return jsonify({
                'status': 'not_found',
                'state': clean_state,
                'error': f'No medicinal plants found listed in "{clean_state}".'
            }), 404

    except Exception as e:
        print(f"Error searching by state name: {e}")
        return jsonify({'error': 'An internal database error occurred.'}), 500


# --- API Endpoint 3: Search by Therapeutic Use (NEW) ---
@app.route('/search/therapeutic/<therapeutic_use>', methods=['GET'])
def search_by_therapeutic_use(therapeutic_use):
    """
    Retrieves a list of all plants that have the specified therapeutic use.
    Searches across all plant parts (root, seed, leaf, etc.) and General category.
    """
    if plant_collection is None:
        return jsonify({'error': 'Database connection failed'}), 500

    clean_use = therapeutic_use.strip()

    try:
        # Build a query that searches for the therapeutic use in any part of therapeutic_uses
        # This uses $or to check all possible nested arrays
        query = {
            "$or": [
                {"therapeutic_uses.root": {"$regex": clean_use, "$options": "i"}},
                {"therapeutic_uses.seed": {"$regex": clean_use, "$options": "i"}},
                {"therapeutic_uses.leaf": {"$regex": clean_use, "$options": "i"}},
                {"therapeutic_uses.bark": {"$regex": clean_use, "$options": "i"}},
                {"therapeutic_uses.flower": {"$regex": clean_use, "$options": "i"}},
                {"therapeutic_uses.fruit": {"$regex": clean_use, "$options": "i"}},
                {"therapeutic_uses.rhizome": {"$regex": clean_use, "$options": "i"}},
                {"therapeutic_uses.whole_plant": {"$regex": clean_use, "$options": "i"}},
                {"therapeutic_uses.General": {"$regex": clean_use, "$options": "i"}}
            ]
        }

        # Project only the names and relevant therapeutic uses
        projection = {"name_scientific": 1, "name_common": 1, "therapeutic_uses": 1, "_id": 0}

        results = plant_collection.find(query, projection)
        plant_list_raw = jsonify_mongo_data(list(results))

        if plant_list_raw:
            # Format the output with plant names and which part is used for the therapeutic purpose
            plant_list = []
            for plant in plant_list_raw:
                therapeutic_data = plant.get('therapeutic_uses', {})
                matching_parts = []

                # Find which parts contain the therapeutic use
                for part, uses in therapeutic_data.items():
                    if uses and isinstance(uses, list):
                        for use in uses:
                            if clean_use.lower() in use.lower():
                                matching_parts.append({
                                    'part': part,
                                    'use': use
                                })

                plant_list.append({
                    'botanical_name': plant.get('name_scientific'),
                    'common_name': plant.get('name_common'),
                    'therapeutic_details': matching_parts
                })

            return jsonify({
                'status': 'success',
                'therapeutic_use_query': therapeutic_use,
                'count': len(plant_list),
                'plants': plant_list
            }), 200
        else:
            return jsonify({
                'status': 'not_found',
                'therapeutic_use_query': therapeutic_use,
                'error': f'No plants found with therapeutic use matching "{therapeutic_use}".'
            }), 404

    except Exception as e:
        print(f"Error searching by therapeutic use: {e}")
        return jsonify({'error': 'An internal database error occurred.'}), 500


#  --- API Endpoint 4: Get All Plant Names (Updated for Search) ---
@app.route('/plants/all_names', methods=['GET'])
def get_all_plant_names():
    """
    Fetches scientific AND common names for the list view.
    """
    if plant_collection is None:
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        # Projection: Get both name fields, exclude ID
        plants = plant_collection.find({}, {"name_scientific": 1, "name_common": 1, "_id": 0})
        
        plant_list = []
        for p in plants:
            s_name = p.get('name_scientific')
            c_name = p.get('name_common')
            
            # Ensure we have at least a scientific name
            if s_name:
                plant_list.append({
                    "scientific_name": s_name,
                    # Handle cases where common name is missing/null/NaN
                    "common_name": c_name if c_name and isinstance(c_name, str) else "" 
                })
        
        # Sort alphabetically by scientific name
        plant_list.sort(key=lambda x: x['scientific_name'])

        return jsonify({
            "status": "success",
            "count": len(plant_list),
            "plants": plant_list 
        }), 200

    except Exception as e:
        print(f"Error fetching names: {e}")
        return jsonify({'error': 'An internal error occurred'}), 500



# --- API Endpoint 5: Get All States with Plant Counts ---
@app.route('/states', methods=['GET'])
def get_all_states():
    """
    Returns a list of all unique states found in the database,
    along with the count of plants available in each.
    """
    if plant_collection is None:
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        # Aggregation Pipeline:
        # 1. $unwind: If a plant has ["Goa", "Maharashtra"], this splits it into two documents.
        # 2. $group: Groups by state name and counts them.
        # 3. $sort: Sorts alphabetically by state name.
        pipeline = [
            {"$unwind": "$state_availability"},
            {"$group": {
                "_id": "$state_availability", 
                "count": {"$sum": 1}
            }},
            {"$sort": {"_id": 1}}
        ]

        results = list(plant_collection.aggregate(pipeline))
        
        # Format the output for Flutter
        state_list = []
        for item in results:
            state_name = item['_id']
            # Basic validation to skip empty or weird data
            if state_name and isinstance(state_name, str) and len(state_name) > 1:
                state_list.append({
                    "name": state_name.strip(),
                    "count": item['count']
                })

        return jsonify({
            "status": "success",
            "data": state_list
        }), 200

    except Exception as e:
        print(f"Error fetching states: {e}")
        return jsonify({'error': 'An internal error occurred'}), 500


# --- API Endpoint 6: Get All Therapeutic Uses (For Grid View) ---
@app.route('/therapeutic/uses', methods=['GET'])
def get_all_therapeutic_uses():
    if plant_collection is None:
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        # Fetch only the therapeutic_uses field
        cursor = plant_collection.find({}, {"therapeutic_uses": 1, "_id": 0})
        
        use_counts = {}
        
        for doc in cursor:
            t_uses = doc.get('therapeutic_uses')
            
            if not t_uses:
                continue

            # HELPER: Function to process a single ailment string (e.g., "Fever" or "Skin Diseases")
            def add_ailment(ailment_raw):
                if not ailment_raw or not isinstance(ailment_raw, str):
                    return
                # 1. Clean up separators like pipes or commas if they exist inside the string
                # e.g. "Cough, Cold" -> ["Cough", "Cold"]
                parts = re.split(r'[|,;]', ailment_raw)
                
                for part in parts:
                    clean = part.strip().title() # Standardize to Title Case
                    if len(clean) > 2 and clean.lower() != 'nan':
                        use_counts[clean] = use_counts.get(clean, 0) + 1

            # --- CASE 1: t_uses is a DICTIONARY (Structured Data) ---
            # e.g., { "leaf": ["Cough", "Fever"], "root": "Skin care" }
            if isinstance(t_uses, dict):
                for part, value in t_uses.items():
                    # Sub-case A: Value is a List (e.g., ["Cough", "Fever"])
                    if isinstance(value, list):
                        for item in value:
                            add_ailment(str(item))
                            
                    # Sub-case B: Value is a String (e.g., "Cough, Fever")
                    elif isinstance(value, str):
                        add_ailment(value)

            # --- CASE 2: t_uses is a LIST (Array of strings without parts) ---
            # e.g., ["Fever", "Cough", "Skin"]
            elif isinstance(t_uses, list):
                for item in t_uses:
                    add_ailment(str(item))

            # --- CASE 3: t_uses is a raw STRING (Legacy/Excel import) ---
            # e.g., "Leaf: Fever | Root: Cough"
            elif isinstance(t_uses, str):
                # Remove keys like "Leaf:" or "Root:" to just get the ailments
                # Regex removes "Word:" patterns
                cleaned_string = re.sub(r'\b\w+:\s*', '', t_uses) 
                add_ailment(cleaned_string)

        # Convert dictionary to list of objects
        sorted_uses = [{"name": k, "count": v} for k, v in use_counts.items()]
        
        # Sort alphabetically
        sorted_uses.sort(key=lambda x: x['name'])
        
        print(f"DEBUG: Successfully extracted {len(sorted_uses)} unique ailments.")
        
        return jsonify({
            "status": "success",
            "count": len(sorted_uses),
            "data": sorted_uses
        }), 200

    except Exception as e:
        print(f"Error processing therapeutic uses: {e}")
        return jsonify({'error': str(e)}), 500



@app.route('/predict', methods=['POST'])
def identify_plant():

    data = request.get_json()
    image_url = data.get('image_url')
    lat = data.get('latitude')
    lon = data.get('longitude')

    if not image_url:
        return jsonify({"error": "No image_url provided"}), 400

    user_id = get_user_id_from_token()
    print("User ID:", user_id)

    payload = {
        "api-key": PLANTNET_API_KEY,
        "images": [image_url],
        "organs": "leaf"
    }

    try:
        response = requests.get(
            PLANTNET_API_URL,
            params=payload,
            timeout=60
        )

        print("PlantNet status:", response.status_code)
        print("PlantNet body:", response.text)

        response.raise_for_status()

        plantnet_data = response.json()

        if not plantnet_data.get("results"):
            return jsonify({"error": "No results from PlantNet"}), 404

        top = plantnet_data["results"][0]
        scientific_name = top["species"]["scientificNameWithoutAuthor"]
        score = top["score"]

        # ✅ Save image to GridFS
        image_bytes = requests.get(image_url).content
        image_id = fs.put(image_bytes, filename="prediction.jpg")

        # ✅ Save history
        if user_id:
            doc = {
                "user_id": ObjectId(user_id),
                "plant_name": scientific_name,
                "confidence": score,
                "image_id": image_id,
                "created_at": datetime.utcnow(),
                "location": {
                    "latitude": lat,
                    "longitude": lon
                } if lat and lon else None
            }
            result = prediction_history_collection.insert_one(doc)
            print("History saved:", result.inserted_id)

        # return jsonify({
        #     "status": "success",
        #     "name": scientific_name,
        #     "score": score
        # })
        return jsonify({
            "status": "success",
            "name": scientific_name,
            "score": score,
            "location": {
                "latitude": lat,
                "longitude": lon
            } if lat and lon else None
        })
    
    except Exception as e:
        print("Predict error:", e)
        return jsonify({"error": str(e)}), 500



@app.route('/plants/add', methods=['POST'])
def add_user_plant():
    user_id = get_user_id_from_token()
    if not user_id:
        return jsonify({"error": "Unauthorized"}), 401

    if 'image' not in request.files:
        return jsonify({"error": "Image required"}), 400

    image = request.files['image']
    
    # GET THE ROLE FROM THE FORM DATA
    user_role = request.form.get('role', 'user') 

    image_id = fs.put(
        image,
        filename=image.filename,
        content_type=image.content_type
    )

    user_plant_collection.insert_one({
        "user_id": ObjectId(user_id),
        "role": user_role,  # ✅ ADDED THIS
        "name_common": request.form.get('common_name'),
        "name_scientific": request.form.get('scientific_name'),
        "location": request.form.get('location'),
        "image_id": image_id,
        "source": "flutter_app",
        "created_at": datetime.utcnow()
    })

    return jsonify({"status": "saved_to_user_plants"}), 201




@app.route('/uploads/history', methods=['GET'])
def get_upload_history():

    user_id = get_user_id_from_token()
    if not user_id:
        return jsonify({"error": "Unauthorized"}), 401

    records = list(
        user_plant_collection
        .find({"user_id": ObjectId(user_id)})
        .sort("created_at", -1)
    )

    records = jsonify_mongo_data(records)

    for r in records:
        r["image_url"] = f"/history/image/{r['image_id']['$oid']}"

    return jsonify(records), 200




@app.route('/history', methods=['GET'])
def get_user_history():

    user_id = get_user_id_from_token()
    if not user_id:
        return jsonify({"error": "Unauthorized"}), 401

    records = list(
        prediction_history_collection
        .find({"user_id": ObjectId(user_id)})
        .sort("created_at", -1)
    )

    records = jsonify_mongo_data(records)

    # attach image route
    for r in records:
        r["image_url"] = f"/history/image/{r['image_id']['$oid']}"

    return jsonify(records), 200


@app.route('/history/image/<file_id>')
def get_history_image(file_id):
    print("Requested file_id:", file_id)

    try:
        obj_id = ObjectId(file_id)
        print("Converted ObjectId:", obj_id)

        grid_out = fs.get(obj_id)

        print("GridFS file found")
        return Response(grid_out.read(), mimetype="image/jpeg")

    except Exception as e:
        print("GridFS error:", e)
        return jsonify({"error": "Image not found"}), 404

@app.route('/complete-curator-profile', methods=['POST'])
@token_required 
def complete_profile(current_user_id):
    data = request.get_json()
    
    try:
        # Saving specific fields: Name, Position, Affiliation, Email
        db.users.update_one(
            {"_id": ObjectId(current_user_id)},
            {"$set": {
                "full_name": data.get('name'),
                "position": data.get('position'),
                "affiliation": data.get('affiliation'),
                "professional_email": data.get('email'),
                "is_profile_complete": True # Unlocks the dashboard
            }}
        )
        return jsonify({"msg": "Curator profile activated"}), 200
    except Exception as e:
        return jsonify({"msg": "Database update failed", "error": str(e)}), 500


@app.route('/get-suggestions', methods=['POST'])
def get_suggestions():

    data = request.get_json()
    image_url = data.get('image_url')

    if not image_url:
        return jsonify({"error": "No image URL provided"}), 400

    try:
        file_id = image_url.split("/")[-1]

        grid_out = fs.get(ObjectId(file_id))
        image_bytes = grid_out.read()

        files = [
            ('images', ('plant.jpg', image_bytes, 'image/jpeg'))
        ]

        params = {
            'api-key': PLANTNET_API_KEY
        }

        data_payload = {
            'organs': 'leaf'
        }

        response = requests.post(
            PLANTNET_API_URL,
            params=params,
            files=files,
            data=data_payload,
            timeout=60
        )

        response.raise_for_status()

        plantnet_data = response.json()

        return jsonify({
            "status": "success",
            "results": plantnet_data.get("results", [])
        }), 200

    except Exception as e:
        print("Suggestion Error:", e)
        return jsonify({"error": str(e)}), 500



@app.route('/admin/all-submissions', methods=['GET'])
def get_all_submissions():
    try:
        records = []
        
        # 1. Grab the role that Flutter is sending in the URL
        user_role = request.args.get('role', 'user')

        # 2. Base Filter: Only get records where "is_verified" is NOT True
        base_filter = {"is_verified": {"$ne": True}}

        # 3. Role-Based Filter: Hide items already reviewed by Curators from other Curators
        if user_role == 'curator':
            base_filter["status"] = {"$ne": "pending_senior_review"}

        # ----------------------------------------------------
        # FETCH 1: AI Predictions (Unverified)
        # ----------------------------------------------------
        query_filter = base_filter.copy()
        cursor_predictions = prediction_history_collection.find(query_filter).sort("created_at", -1)
        
        for doc in cursor_predictions:
            records.append({
                "id": str(doc.get("_id")),
                "type": "prediction",
                "submittedName": doc.get("plant_name") or "Unknown",
                "score": f"{((doc.get('confidence', 0)) * 100):.1f}%",
                "date": doc.get("created_at").strftime("%Y-%m-%d") if doc.get("created_at") else "N/A",
                "imageId": str(doc.get("image_id")),
                "uploader_role": "prediction",
                # ADDED THESE 3 FIELDS FOR FLUTTER:
                "status": doc.get("status", "pending"), 
                "proposed_common_name": doc.get("proposed_common_name"),
                "proposed_scientific_name": doc.get("proposed_scientific_name")
            })

        # ----------------------------------------------------
        # FETCH 2: Manual Uploads (Unverified)
        # ----------------------------------------------------
        manual_filter = base_filter.copy()
        manual_filter["role"] = {"$in": ["curator", "senior_curator"]}
        
        cursor_user_plants = user_plant_collection.find(manual_filter).sort("created_at", -1)
        
        for doc in cursor_user_plants:
            records.append({
                "id": str(doc.get("_id")),
                "type": "manual_upload",
                "submittedName": doc.get("name_common") or "Unknown",
                "scientific_name": doc.get("name_scientific") or "N/A",
                "score": "Manual",
                "date": doc.get("created_at").strftime("%Y-%m-%d") if doc.get("created_at") else "N/A",
                "imageId": str(doc.get("image_id")),
                "uploader_role": doc.get("role"),
                # ADDED THESE 3 FIELDS FOR FLUTTER:
                "status": doc.get("status", "pending"), 
                "proposed_common_name": doc.get("proposed_common_name"),
                "proposed_scientific_name": doc.get("proposed_scientific_name")
            })

        return jsonify({"status": "success", "data": records}), 200
    except Exception as e:
        print(f"Error fetching submissions: {e}")
        return jsonify({"error": str(e)}), 500

# @app.route('/admin/all-submissions', methods=['GET'])
# def get_all_submissions():
#     try:
#         records = []

#         # Filter: Only get records where "is_verified" is NOT True
#         query_filter = {"is_verified": {"$ne": True}}

#         # 1. Fetch AI History (Unverified)
#         cursor_predictions = prediction_history_collection.find(query_filter).sort("created_at", -1)
#         for doc in cursor_predictions:
#             records.append({
#                 "id": str(doc.get("_id")),
#                 "type": "prediction",
#                 "submittedName": doc.get("plant_name") or "Unknown",
#                 "score": f"{((doc.get('confidence', 0)) * 100):.1f}%",
#                 "date": doc.get("created_at").strftime("%Y-%m-%d") if doc.get("created_at") else "N/A",
#                 "imageId": str(doc.get("image_id")),
#                 "uploader_role": "prediction"
#             })

#         # 2. Fetch Manual Uploads (Unverified)
#         # We merge the is_verified filter with the role filter
#         manual_filter = {
#             "role": {"$in": ["curator", "senior_curator"]},
#             "is_verified": {"$ne": True}
#         }
#         cursor_user_plants = user_plant_collection.find(manual_filter).sort("created_at", -1)
        
#         for doc in cursor_user_plants:
#             records.append({
#                 "id": str(doc.get("_id")),
#                 "type": "manual_upload",
#                 "submittedName": doc.get("name_common") or "Unknown",
#                 "scientific_name": doc.get("name_scientific") or "N/A",
#                 "score": "Manual",
#                 "date": doc.get("created_at").strftime("%Y-%m-%d") if doc.get("created_at") else "N/A",
#                 "imageId": str(doc.get("image_id")),
#                 "uploader_role": doc.get("role")
#             })

#         return jsonify({"status": "success", "data": records}), 200
#     except Exception as e:
#         return jsonify({"error": str(e)}), 500
    

# @app.route('/admin/verify-submission', methods=['POST'])
# def verify_submission():
#     try:
#         data = request.json
#         original_id = data.get('id')
#         source_type = data.get('type') 

#         # 1. Prepare the document
#         verified_doc = {
#             "original_id": ObjectId(original_id) if original_id else None,
#             "final_common_name": data.get('common_name'),
#             "final_scientific_name": data.get('scientific_name'),
#             "image_id": ObjectId(data.get('imageId')) if data.get('imageId') else None,
#             "verified_by": data.get('curator_id'), 
#             "source_type": source_type,
#             "verified_at": datetime.utcnow()
#         }

#         # 2. INSERT using the standardized collection
#         # We use mongo.db directly here to be safe
#         result = mongo.db.final_verified_plants.insert_one(verified_doc)
#         print(f"✅ Document saved to final_verified_plants with ID: {result.inserted_id}")

#         # 3. UPDATE original records
#         if source_type == 'prediction':
#             prediction_history_collection.update_one(
#                 {"_id": ObjectId(original_id)}, 
#                 {"$set": {"is_verified": True}}
#             )
#         else:
#             user_plant_collection.update_one(
#                 {"_id": ObjectId(original_id)}, 
#                 {"$set": {"is_verified": True}}
#             )

#         return jsonify({"status": "success", "message": "Record moved to verified table"}), 200
#     except Exception as e:
#         print(f"❌ Verification Error: {e}")
#         return jsonify({"error": str(e)}), 500


@app.route('/admin/verify-submission', methods=['POST'])
def verify_submission():
    try:
        data = request.json
        original_id = data.get('id')
        source_type = data.get('type') 
        curator_role = data.get('curator_role') # Grab the role we sent from Flutter

        # ==========================================
        # BRANCH A: SENIOR CURATOR (Final Approval)
        # ==========================================
        if curator_role == 'senior_curator':
            # 1. Prepare the document for the final verified database
            verified_doc = {
                "original_id": ObjectId(original_id) if original_id else None,
                "final_common_name": data.get('common_name'),
                "final_scientific_name": data.get('scientific_name'),
                "image_id": ObjectId(data.get('imageId')) if data.get('imageId') else None,
                "verified_by": data.get('curator_id'), 
                "source_type": source_type,
                "verified_at": datetime.utcnow()
            }

            # 2. INSERT into the final collection
            result = db.final_verified_plants.insert_one(verified_doc)
            print(f"✅ Document saved to final_verified_plants with ID: {result.inserted_id}")

            # 3. UPDATE original records to show it is permanently verified
            update_fields = {"$set": {"is_verified": True, "status": "verified"}}
            
            if source_type == 'prediction':
                prediction_history_collection.update_one({"_id": ObjectId(original_id)}, update_fields)
            else:
                user_plant_collection.update_one({"_id": ObjectId(original_id)}, update_fields)

            return jsonify({"status": "success", "message": "Record permanently verified and published"}), 200

        # ==========================================
        # BRANCH B: REGULAR CURATOR (Propose for Review)
        # ==========================================
        elif curator_role == 'curator':
            # 1. We DON'T put it in final_verified_plants yet.
            # 2. We update the original record so a Senior Curator can see the proposed names.
            update_fields = {
                "$set": {
                    "status": "pending_senior_review", # Changing the status
                    "proposed_common_name": data.get('common_name'),
                    "proposed_scientific_name": data.get('scientific_name'),
                    "reviewed_by_curator_id": data.get('curator_id'),
                    "reviewed_at": datetime.utcnow()
                }
            }

            if source_type == 'prediction':
                prediction_history_collection.update_one({"_id": ObjectId(original_id)}, update_fields)
            else:
                user_plant_collection.update_one({"_id": ObjectId(original_id)}, update_fields)
            
            return jsonify({"status": "success", "message": "Record moved to Senior Review queue"}), 200

        # ==========================================
        # BRANCH C: UNAUTHORIZED
        # ==========================================
        else:
            return jsonify({"error": "Unauthorized role for verification."}), 403

    except Exception as e:
        print(f"❌ Verification Error: {e}")
        return jsonify({"error": str(e)}), 500

@app.route('/predict-local', methods=['POST'])
def predict_local():

    if 'image' not in request.files:
        return jsonify({"error": "Image required"}), 400

    file = request.files['image']

    lat = request.form.get('latitude')
    lon = request.form.get('longitude')

    try:
        # read image
        img_bytes = file.read()

        # save image to GridFS
        image_id = fs.put(
            img_bytes,
            filename="local_prediction.jpg",
            content_type="image/jpeg"
        )

        # load image for model
        img = Image.open(io.BytesIO(img_bytes)).convert("RGB")

        tensor = val_tfms(img).unsqueeze(0).to(DEVICE)

        with torch.no_grad():
            logits = local_model(tensor)
            probs = F.softmax(logits, dim=1)

        # top1
        top1_prob, top1_idx = probs.max(dim=1)

        species_id = IDX_TO_CLASS[top1_idx.item()]

        prediction = {
            "species_id": species_id,
            "species_name": SPECIES_NAMES.get(species_id, "Unknown").replace("_"," "),
            "confidence": round(top1_prob.item()*100, 2)
        }

        # top5
        top5_probs, top5_idxs = probs.topk(5)

        top5 = []

        for prob, idx in zip(top5_probs[0], top5_idxs[0]):

            sid = IDX_TO_CLASS[idx.item()]

            top5.append({
                "species_id": sid,
                "species_name": SPECIES_NAMES.get(sid,"Unknown").replace("_"," "),
                "confidence": round(prob.item()*100,2)
            })

        # save to MongoDB
        doc = {

            "image_id": image_id,

            "prediction": prediction,

            "top5": top5,

            "location": {
                "latitude": float(lat),
                "longitude": float(lon)
            } if lat and lon else None,

            "created_at": datetime.utcnow()
        }

        local_prediction_collection.insert_one(doc)

        print("✅ Local prediction saved")

        return jsonify({
            "status": "success",
            "prediction": prediction,
            "top5": top5
        })

    except Exception as e:

        print("Local predict error:", e)

        return jsonify({"error": str(e)}), 500


if __name__ == '__main__':
    app.run(host="0.0.0.0", port=5001, debug=True, use_reloader=False, threaded=False)